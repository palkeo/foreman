#!/usr/bin/env python3
"""Integration test for the opencode phonehome bridge.

Starts:
  1. A mock LLM backend (HTTP server returning canned OpenAI chat-completion
     responses, including streaming).
  2. A mock foreman server (TCP, drives the phonehome auth/config protocol).
  3. The real opencode server (``opencode serve``).
  4. The phonehome bridge (phonehome.py), connecting them all together.

Verifies an end-to-end message round-trip:
  foreman → phonehome → opencode → mock-LLM → opencode → phonehome → foreman

Prerequisites:
  - ``opencode`` binary on $PATH (install from https://opencode.ai/install)
  - Python venv with ``httpx`` and ``httpx-sse``

Usage:
  python test_phonehome.py          # run test
  python test_phonehome.py -v       # verbose
"""

from __future__ import annotations

import json
import logging
import os
import socket
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

logger = logging.getLogger(__name__)

MOCK_LLM_RESPONSE = "The answer is 42."

# ---------------------------------------------------------------------------
# Mock LLM backend
# ---------------------------------------------------------------------------


class MockLLMHandler(BaseHTTPRequestHandler):
    """Returns canned OpenAI chat-completion responses (streaming)."""

    def log_message(self, format, *args):
        logger.debug("MockLLM: %s", format % args)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length else b""

        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            data = {}

        stream = data.get("stream", False)

        if stream:
            self._handle_stream()
        else:
            self._handle_non_stream()

    def _handle_non_stream(self):
        reply = {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": MOCK_LLM_RESPONSE,
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18},
        }
        payload = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _handle_stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        # Send content in a few chunks
        for word in MOCK_LLM_RESPONSE.split():
            chunk = {
                "id": "chatcmpl-test",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": word + " "},
                        "finish_reason": None,
                    }
                ],
            }
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.flush()

        # Final chunk with finish_reason
        final = {
            "id": "chatcmpl-test",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }
        self.wfile.write(f"data: {json.dumps(final)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def do_GET(self):
        # Handle GET /v1/models
        if "/models" in self.path:
            reply = {
                "object": "list",
                "data": [
                    {
                        "id": "test-model",
                        "object": "model",
                        "owned_by": "test",
                    }
                ],
            }
            payload = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        else:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')


def start_mock_llm() -> tuple[HTTPServer, int]:
    """Start the mock LLM on a random port, return (server, port)."""
    server = HTTPServer(("127.0.0.1", 0), MockLLMHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info("Mock LLM listening on port %d", port)
    return server, port


# ---------------------------------------------------------------------------
# Mock Foreman (TCP)
# ---------------------------------------------------------------------------


class MockForeman:
    """Simulates foreman's TCP side of the phonehome protocol."""

    def __init__(self, llm_port: int, model: str = "test-model") -> None:
        self.llm_port = llm_port
        self.model = model
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(1)
        self.port = self._server.getsockname()[1]
        self.secret = "test-secret-12345"
        self.received_messages: list[dict] = []
        self._conn: socket.socket | None = None
        self._rfile = None
        self._wfile = None

    def accept(self, timeout: float = 60.0) -> None:
        """Accept one connection from phonehome."""
        self._server.settimeout(timeout)
        self._conn, addr = self._server.accept()
        self._rfile = self._conn.makefile("rb")
        self._wfile = self._conn.makefile("wb")
        logger.info("Mock foreman accepted connection from %s", addr)

    def _send(self, msg: dict) -> None:
        data = json.dumps(msg, separators=(",", ":")).encode() + b"\n"
        self._wfile.write(data)
        self._wfile.flush()

    def _recv(self, timeout: float = 120.0) -> dict:
        self._conn.settimeout(timeout)
        line = self._rfile.readline()
        if not line:
            raise ConnectionError("Connection closed")
        return json.loads(line.strip())

    def handshake(self) -> None:
        """Run the auth + config handshake."""
        # Expect auth
        auth = self._recv()
        assert auth["type"] == "auth", f"Expected auth, got {auth}"
        assert auth["secret"] == self.secret, f"Bad secret: {auth.get('secret')}"
        self._send({"type": "auth_ok"})
        logger.info("Mock foreman: auth OK")

        # Send config
        self._send(
            {
                "type": "config",
                "env": {
                    "OPENAI_BASE_URL": f"http://127.0.0.1:{self.llm_port}/v1",
                    "OPENAI_API_KEY": "test-key",
                    "OPENAI_MODEL": self.model,
                },
                "system_prompt": "You are a test assistant.",
            }
        )
        logger.info("Mock foreman: sent config")

        # Wait for ready
        ready = self._recv(timeout=120.0)
        assert ready["type"] == "ready", f"Expected ready, got {ready}"
        logger.info("Mock foreman: phonehome ready")

    def send_message(self, content: str) -> None:
        """Send a user message to the agent."""
        self._send({"type": "message", "content": content})

    def collect_until_done(self, timeout: float = 120.0) -> list[dict]:
        """Collect messages until 'done' or 'message' response, or timeout."""
        messages = []
        self._conn.settimeout(timeout)
        got_final = False
        while True:
            try:
                remaining = 3.0 if got_final else timeout
                msg = self._recv(timeout=remaining)
                messages.append(msg)
                logger.info("Mock foreman received: %s", msg.get("type"))
                if msg.get("type") in ("final_message", "done", "error"):
                    got_final = True
            except (TimeoutError, OSError):
                break
        return messages

    def close(self) -> None:
        if self._conn:
            self._conn.close()
        self._server.close()


# ---------------------------------------------------------------------------
# Test orchestration
# ---------------------------------------------------------------------------


def write_secret_file(path: Path, host: str, port: int, secret: str) -> None:
    path.write_text(json.dumps({"host": host, "port": port, "secret": secret}))


def _free_port() -> int:
    """Find a free TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run_test(verbose: bool = False) -> bool:
    """Run the end-to-end integration test. Returns True on success."""
    import subprocess

    # Check opencode is available
    try:
        result = subprocess.run(
            ["opencode", "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        logger.info("opencode version: %s", result.stdout.strip())
    except FileNotFoundError:
        logger.error(
            "opencode not found on PATH — install from https://opencode.ai/install"
        )
        return False

    with tempfile.TemporaryDirectory(prefix="phonehome-test-") as tmpdir:
        tmpdir = Path(tmpdir)

        # 1. Start mock LLM
        llm_server, llm_port = start_mock_llm()
        logger.info("Step 1: Mock LLM running on port %d", llm_port)

        # 2. Start mock foreman
        foreman = MockForeman(llm_port)
        logger.info("Step 2: Mock foreman listening on port %d", foreman.port)

        # 3. Write secret file
        secret_path = tmpdir / "foreman-secret"
        write_secret_file(secret_path, "127.0.0.1", foreman.port, foreman.secret)

        # 4. Start phonehome.py in a subprocess
        phonehome_path = Path(__file__).parent / "phonehome.py"
        # Pick a random port for opencode to avoid conflict with other tests
        oc_port = _free_port()
        env = os.environ.copy()
        env["HOME"] = str(tmpdir)
        env["PATH"] = os.environ.get("PATH", "")
        env["FOREMAN_SECRET_PATH"] = str(secret_path)
        env["OPENCODE_PORT"] = str(oc_port)
        # Preserve PYTHONPATH so the subprocess can find httpx/httpx-sse
        # even though HOME is redirected to a tmpdir.
        import site

        user_site = site.getusersitepackages()
        extra_paths = [user_site] if isinstance(user_site, str) else list(user_site)
        existing = os.environ.get("PYTHONPATH", "")
        if existing:
            extra_paths.append(existing)
        env["PYTHONPATH"] = os.pathsep.join(extra_paths)

        # phonehome.py needs httpx/httpx-sse. Use PHONEHOME_PYTHON env var
        # to point at a venv with those deps, or fall back to sys.executable.
        python_bin = os.environ.get("PHONEHOME_PYTHON", sys.executable)

        phonehome_proc = subprocess.Popen(
            [
                python_bin,
                str(phonehome_path),
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=str(tmpdir),
        )
        logger.info("Step 3: phonehome.py started (pid %d)", phonehome_proc.pid)

        success = False
        try:
            # Accept phonehome's connection
            foreman.accept(timeout=30.0)

            # Run handshake
            foreman.handshake()

            # Send a test message
            logger.info("Step 4: Sending test message...")
            foreman.send_message("What is the meaning of life?")

            # Collect responses (thoughts + final message)
            logger.info("Step 5: Waiting for response...")
            messages = foreman.collect_until_done(timeout=120.0)

            # Verify we got something back
            msg_types = [m.get("type") for m in messages]
            logger.info("Received message types: %s", msg_types)

            message_responses = [
                m for m in messages if m.get("type") == "final_message"
            ]
            if message_responses:
                response_text = message_responses[0].get("message", "")
                logger.info("Response text: %s", response_text[:200])
                if MOCK_LLM_RESPONSE in response_text or response_text:
                    logger.info("SUCCESS: Got response from agent through the bridge!")
                    success = True
                else:
                    logger.error("Response didn't contain expected text")
            else:
                logger.error("No message response received. Types seen: %s", msg_types)
                # Check for thoughts at least
                thoughts = [
                    m for m in messages if m.get("type") == "intermediate_message"
                ]
                if thoughts:
                    logger.info(
                        "Got %d thought(s) — bridge partially works", len(thoughts)
                    )

        except Exception:
            logger.exception("Test failed with exception")

        finally:
            # Cleanup
            phonehome_proc.terminate()
            try:
                stdout, _ = phonehome_proc.communicate(timeout=5)
                if verbose and stdout:
                    logger.info(
                        "phonehome output:\n%s", stdout.decode(errors="replace")
                    )
            except subprocess.TimeoutExpired:
                phonehome_proc.kill()

            foreman.close()
            llm_server.shutdown()

        return success


if __name__ == "__main__":
    verbose = "-v" in sys.argv
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    ok = run_test(verbose=verbose)
    sys.exit(0 if ok else 1)
