"""Phone-home service: connects to foreman, runs opencode agent.

1. Reads /etc/foreman-secret for connection info
2. Opens TCP connection to foreman's channel server
3. Authenticates, receives config, starts opencode server
4. Bridges opencode HTTP/SSE messages to/from foreman over TCP

Uses the opencode HTTP API (https://opencode.ai/docs/sdk/) instead of
the Claude Agent SDK. The opencode server runs locally and provides an
agentic coding loop with built-in tools (bash, file read/write/edit, etc.)
backed by any OpenAI-compatible LLM provider (via LiteLLM gateway).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

import httpx
from httpx_sse import aconnect_sse

logger = logging.getLogger(__name__)

SECRET_PATH = Path(os.environ.get("FOREMAN_SECRET_PATH", "/etc/foreman-secret"))
OPENCODE_PORT = int(os.environ.get("OPENCODE_PORT", "4096"))
OPENCODE_BASE = f"http://127.0.0.1:{OPENCODE_PORT}"

TIMEOUT = 60 * 60 * 6


def _read_secret() -> dict:
    """Read connection info from /etc/foreman-secret.

    Retries every 0.1s for up to 30s if the file doesn't exist yet.
    The host pushes the secret after starting the instance — it is
    the last setup step before the host is ready for the phone-home
    connection.  VMs cannot receive ``incus file push`` while stopped
    (the incus agent must be running), so the push must happen after
    start.  This retry loop waits for the file to appear.
    """
    deadline = time.monotonic() + 30
    while True:
        try:
            return json.loads(SECRET_PATH.read_text())
        except Exception:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


class TCPBridge:
    """Manages the TCP connection to foreman."""

    def __init__(self, host: str, port: int) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.connect((host, port))
        self._rfile = self._sock.makefile("rb")
        self._wfile = self._sock.makefile("wb")
        self._write_lock = asyncio.Lock()
        self._recv_queue: asyncio.Queue[dict] = asyncio.Queue()
        self._reader_task: asyncio.Task | None = None

    def send_sync(self, msg: dict) -> None:
        """Send a message synchronously (for auth handshake)."""
        data = json.dumps(msg, separators=(",", ":")).encode() + b"\n"
        self._wfile.write(data)
        self._wfile.flush()

    def recv_sync(self, timeout: float = 10.0) -> dict:
        """Receive a message synchronously (for auth handshake)."""
        self._sock.settimeout(timeout)
        line = self._rfile.readline()
        self._sock.settimeout(None)
        if not line:
            raise ConnectionError("Connection closed during handshake")
        return json.loads(line.strip())

    async def send(self, msg: dict) -> None:
        """Send a message asynchronously."""
        data = json.dumps(msg, separators=(",", ":")).encode() + b"\n"
        loop = asyncio.get_event_loop()
        async with self._write_lock:
            await loop.run_in_executor(None, self._write_bytes, data)

    def _write_bytes(self, data: bytes) -> None:
        self._wfile.write(data)
        self._wfile.flush()

    async def recv(self) -> dict:
        """Receive the next message from the queue."""
        return await self._recv_queue.get()

    def start_reader(self) -> None:
        """Start the background reader task."""
        self._reader_task = asyncio.ensure_future(self._read_loop())

    async def _read_loop(self) -> None:
        """Read lines from TCP in a thread, push to asyncio queue."""
        loop = asyncio.get_event_loop()
        while True:
            line = await loop.run_in_executor(None, self._rfile.readline)
            if not line:
                await self._recv_queue.put({"type": "_eof"})
                return
            try:
                msg = json.loads(line.strip())
                await self._recv_queue.put(msg)
            except json.JSONDecodeError:
                logger.warning("Invalid JSON from foreman: %r", line[:200])

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        self._sock.close()


def _write_opencode_config(config: dict) -> None:
    """Write opencode.json with LiteLLM gateway configuration.

    Reads OPENAI_BASE_URL, OPENAI_API_KEY, and OPENAI_MODEL from
    environment (set from foreman config push).
    """
    base_url = os.environ.get("OPENAI_BASE_URL", "")
    api_key = os.environ.get("OPENAI_API_KEY", "")
    model = os.environ.get("OPENAI_MODEL", "")

    if not base_url or not model:
        logger.warning(
            "OPENAI_BASE_URL=%r OPENAI_MODEL=%r — opencode may not work",
            base_url,
            model,
        )

    opencode_cfg = {
        "$schema": "https://opencode.ai/config.json",
        "provider": {
            "gateway": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "LLM Gateway",
                "options": {
                    "baseURL": base_url,
                    "apiKey": api_key,
                },
                "models": {
                    model: {
                        "name": model,
                    }
                },
            }
        },
        "model": f"gateway/{model}",
        "permission": {"*": "allow"},
    }

    config_path = Path.home() / "opencode.json"
    config_path.write_text(json.dumps(opencode_cfg, indent=2))
    logger.info("Wrote opencode config to %s", config_path)


def _log_process_output(proc: subprocess.Popen) -> None:
    """Read process stdout line-by-line and log each line. Runs in a thread."""
    assert proc.stdout is not None
    for line in proc.stdout:
        text = line.decode(errors="replace").rstrip()
        if text:
            logger.info("[opencode] %s", text)


def _start_opencode_server() -> subprocess.Popen:
    """Start 'opencode serve' as a subprocess with live output logging."""
    logger.info("Starting opencode server on port %d", OPENCODE_PORT)
    env = {
        **os.environ,
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
    }
    proc = subprocess.Popen(
        ["opencode", "serve", "--print-logs", "--port", str(OPENCODE_PORT)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        cwd=str(Path.home()),
        env=env,
    )
    threading.Thread(target=_log_process_output, args=(proc,), daemon=True).start()
    return proc


async def _wait_for_opencode(proc: subprocess.Popen, timeout: float = 60.0) -> None:
    """Wait until the opencode server is healthy."""
    deadline = time.monotonic() + timeout
    async with httpx.AsyncClient() as client:
        while time.monotonic() < deadline:
            # Check if the process died before becoming healthy.
            if proc.poll() is not None:
                raise RuntimeError(
                    f"opencode server exited with code {proc.returncode}"
                )
            try:
                resp = await client.get(f"{OPENCODE_BASE}/global/health")
                resp.raise_for_status()
                logger.info("opencode server ready")
                return
            except httpx.HTTPError as exc:
                logger.warning("opencode health check: %s", exc)
            await asyncio.sleep(1.0)
    raise TimeoutError(f"opencode server not healthy after {timeout}s")


async def _create_session(client: httpx.AsyncClient) -> str:
    """Create a new opencode session, return session ID."""
    resp = await client.post(f"{OPENCODE_BASE}/session")
    resp.raise_for_status()
    data = resp.json()
    session_id = data.get("id", "")
    logger.info("Created opencode session: %s", session_id)
    return session_id


async def _send_prompt(
    client: httpx.AsyncClient,
    session_id: str,
    text: str,
    *,
    system: str = "",
) -> str:
    """Send a prompt to the opencode session via POST /session/{id}/message.

    The opencode API is synchronous: POST blocks until the LLM finishes
    and returns the full assistant response (with ``info`` and ``parts``).

    Returns the concatenated text from all ``text`` parts in the response,
    or an empty string if no text parts are found.
    """
    body: dict = {
        "parts": [{"type": "text", "text": text}],
    }
    if system:
        body["system"] = system
    resp = await client.post(
        f"{OPENCODE_BASE}/session/{session_id}/message",
        json=body,
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    logger.info("Sent prompt to session %s", session_id)

    # Extract text from the response parts
    data = resp.json()
    parts = data.get("parts", [])
    text_parts = [p.get("text", "") for p in parts if p.get("type") == "text"]
    return "\n".join(text_parts)


async def _collect_response(client: httpx.AsyncClient, session_id: str) -> str:
    """Fetch session messages and return the last assistant response text.

    Uses GET /session/{id}/message which returns a JSON array.  Each element
    has ``info`` (with ``role``, ``id``, …) and ``parts`` (inline, with
    ``type`` and ``text`` fields).
    """
    resp = await client.get(
        f"{OPENCODE_BASE}/session/{session_id}/message",
        timeout=30.0,
    )
    resp.raise_for_status()
    data = resp.json()

    messages = data if isinstance(data, list) else data.get("messages", [])

    # Walk messages in reverse to find the last assistant message.
    # The opencode API nests role under ``info``.
    for msg in reversed(messages):
        info = msg.get("info", {})
        role = info.get("role", "")
        if role == "assistant":
            # Parts are inline in the list response
            parts = msg.get("parts", [])
            text_parts = [p.get("text", "") for p in parts if p.get("type") == "text"]
            if text_parts:
                return "\n".join(text_parts)
    return ""


async def _get_message_role(
    client: httpx.AsyncClient,
    session_id: str,
    message_id: str,
    role_cache: dict[str, str],
) -> str:
    """Return the role ("user" or "assistant") for a message, with caching."""
    if message_id in role_cache:
        return role_cache[message_id]
    try:
        resp = await client.get(
            f"{OPENCODE_BASE}/session/{session_id}/message",
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json()
        messages = data if isinstance(data, list) else data.get("messages", [])
        for msg in messages:
            info = msg.get("info", {})
            mid = info.get("id", "")
            if mid:
                role_cache[mid] = info.get("role", "")
        logger.info("SSE: fetched roles for %d messages", len(role_cache))
    except Exception:
        logger.exception("SSE: failed to fetch message roles")
    return role_cache.get(message_id, "")


async def _stream_opencode_events(
    bridge: TCPBridge,
    session_id: str,
    stop_event: asyncio.Event,
    connected: asyncio.Event | None = None,
) -> None:
    """Subscribe to opencode SSE events, forward thoughts to foreman.

    Listens for ``message.part.updated`` events on the opencode ``/event``
    SSE endpoint.  Each event carries the full ``Part`` object and an
    optional ``delta`` string.  Streaming tokens include ``delta``; the
    final update after the part is complete omits it.

    Only forwards finalised parts from *assistant* messages (skips user
    message parts).  Both "text" and "reasoning" part types are forwarded
    as thoughts.

    If *connected* is given, it is set once the SSE stream is open so
    that callers can wait until events will actually be captured.
    """
    role_cache: dict[str, str] = {}
    async with httpx.AsyncClient(timeout=httpx.Timeout(None)) as client:
        while not stop_event.is_set():
            try:
                logger.info("SSE: connecting to %s/event", OPENCODE_BASE)
                async with aconnect_sse(
                    client, "GET", f"{OPENCODE_BASE}/event"
                ) as event_source:
                    logger.info("SSE: stream opened")
                    if connected is not None:
                        connected.set()
                    async for event in event_source.aiter_sse():
                        if stop_event.is_set():
                            return

                        try:
                            data = json.loads(event.data) if event.data else {}
                        except json.JSONDecodeError:
                            logger.warning("SSE: bad JSON: %s", event.data[:200])
                            continue

                        # The SSE ``event:`` field is always "message"
                        # for opencode; the real type lives in the JSON
                        # data's ``type`` key.
                        event_type = data.get("type", event.event or "")
                        logger.info(
                            "SSE: event type=%s  sse_event=%r",
                            event_type,
                            event.event,
                        )

                        if event_type == "message.part.updated":
                            props = data.get("properties", {})
                            has_delta = "delta" in props
                            part = props.get("part", {})
                            part_type = part.get("type", "?")
                            msg_id = part.get("messageID", "")
                            text = part.get("text", "")

                            logger.info(
                                "SSE: part.updated  part_type=%s  has_delta=%s"
                                "  messageID=%s  text_len=%d",
                                part_type,
                                has_delta,
                                msg_id[:8],
                                len(text),
                            )

                            # Streaming deltas include a "delta" key;
                            # finalised parts do not.  Only forward the
                            # final version to avoid per-token noise.
                            if has_delta:
                                continue

                            # Skip user message parts.
                            role = await _get_message_role(
                                client,
                                session_id,
                                msg_id,
                                role_cache,
                            )
                            logger.info(
                                "SSE: finalised part  type=%s  role=%s  text=%s",
                                part_type,
                                role,
                                text[:120],
                            )
                            if role != "assistant":
                                logger.info(
                                    "SSE: skipping non-assistant part (role=%s)", role
                                )
                                continue

                            if text.strip():
                                logger.info(
                                    "SSE: forwarding thought  type=%s  len=%d",
                                    part_type,
                                    len(text),
                                )
                                msg = {"type": "intermediate_message", "message": text}
                                await bridge.send(msg)
            except httpx.ReadError:
                if stop_event.is_set():
                    return
                logger.warning("SSE: connection lost, reconnecting...")
                await asyncio.sleep(1)
            except Exception:
                if stop_event.is_set():
                    return
                logger.exception("SSE: error in stream")
                await asyncio.sleep(1)


async def _forward_foreman(
    client: httpx.AsyncClient,
    bridge: TCPBridge,
    session_id: str,
    system_prompt: str = "",
    sse_ready: asyncio.Event | None = None,
) -> None:
    """Read foreman messages, forward to opencode, collect responses.

    The opencode ``POST /session/{id}/message`` API is synchronous: it blocks
    until the LLM finishes and returns the full assistant response inline.
    We therefore get the response text directly from ``_send_prompt`` without
    needing to poll.

    The foreman system prompt is injected via the ``system`` field on
    every user message, so the LLM sees it as system-level instructions
    rather than a user task to respond to.

    If *sse_ready* is given, wait for it before processing the first
    message so that SSE thought events are not missed.
    """
    if sse_ready is not None:
        logger.info("Waiting for SSE connection before processing messages...")
        await sse_ready.wait()
        logger.info("SSE connected, processing messages.")
    while True:
        msg = await bridge.recv()
        msg_type = msg.get("type")

        if msg_type == "_eof":
            logger.info("Foreman connection closed")
            return
        elif msg_type == "message":
            content = msg.get("content", "")
            logger.info("Forwarding message to opencode: %s", content[:200])

            try:
                # POST is synchronous — blocks until the LLM responds.
                response_text = await _send_prompt(
                    client,
                    session_id,
                    content,
                    system=system_prompt,
                )

                if response_text:
                    msg = {"type": "final_message", "message": response_text}
                    await bridge.send(msg)
                else:
                    # Fallback: poll the message list in case the inline
                    # response didn't contain text parts.
                    logger.warning("No inline response; falling back to poll")
                    response_text = await _collect_response(client, session_id)
                    if response_text:
                        msg = {"type": "final_message", "message": response_text}
                        await bridge.send(msg)
                    else:
                        logger.warning("No response from opencode")
                        await bridge.send(
                            {
                                "type": "final_message",
                                "message": "(No response from agent)",
                            }
                        )
            except Exception:
                logger.exception("Error forwarding to opencode")
                tb = traceback.format_exc()
                await bridge.send(
                    {"type": "error", "message": f"opencode processing error:\n{tb}"}
                )
        else:
            logger.warning("Unknown message type from foreman: %s", msg_type)


async def _run_opencode_session(bridge: TCPBridge, config: dict) -> None:
    """Run the opencode agent, bridging messages to/from foreman."""
    system_prompt = config.get("system_prompt", "")

    # Write opencode config with LiteLLM gateway settings
    _write_opencode_config(config)

    # Start the opencode server
    proc = _start_opencode_server()
    stop_event = asyncio.Event()

    try:
        # Wait for server to be ready
        await _wait_for_opencode(proc, timeout=60.0)

        async with httpx.AsyncClient(timeout=httpx.Timeout(TIMEOUT)) as client:
            # Create a session
            session_id = await _create_session(client)

            # Start SSE event listener for real-time thoughts.
            # The sse_connected event ensures _forward_foreman waits
            # until the SSE stream is open before sending the first
            # message, so no thought events are missed.
            sse_connected = asyncio.Event()
            sse_task = asyncio.create_task(
                _stream_opencode_events(
                    bridge,
                    session_id,
                    stop_event,
                    connected=sse_connected,
                )
            )

            # Forward messages from foreman to opencode.
            # The system prompt is injected via the `system` field on
            # the first user message rather than sent as a separate
            # message (which would cause the LLM to hallucinate a task).
            foreman_task = asyncio.create_task(
                _forward_foreman(
                    client,
                    bridge,
                    session_id,
                    system_prompt,
                    sse_ready=sse_connected,
                )
            )

            done, pending = await asyncio.wait(
                [sse_task, foreman_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            logger.warning("A task completed. done=%r, pending=%r", done, pending)

            stop_event.set()
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            for task in done:
                with contextlib.suppress(Exception):
                    task.result()

    except Exception:
        logger.exception("opencode session error")
        tb = traceback.format_exc()
        await bridge.send({"type": "error", "message": tb})
    finally:
        stop_event.set()
        # Terminate the opencode server
        if proc.poll() is None:
            logger.info("Terminating opencode server (pid %d)", proc.pid)
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    await bridge.send({"type": "done", "message": "session complete"})


async def _async_main() -> None:
    """Async entry point."""
    secret_info = _read_secret()
    secret = secret_info["secret"]
    host = secret_info["host"]
    port = secret_info["port"]

    logger.info("Connecting to foreman at %s:%d", host, port)
    bridge = TCPBridge(host, port)

    try:
        # Authenticate
        bridge.send_sync({"type": "auth", "secret": secret})
        reply = bridge.recv_sync(timeout=10.0)
        if reply.get("type") != "auth_ok":
            logger.error("Auth failed: %s", reply)
            sys.exit(1)
        logger.info("Authenticated with foreman")

        # Wait for config
        config = bridge.recv_sync(timeout=10.0)
        if config.get("type") != "config":
            logger.error("Expected config, got: %s", config.get("type"))
            sys.exit(1)
        logger.info("Received config from foreman")

        # Set environment variables
        for key, value in config.get("env", {}).items():
            os.environ[key] = value

        # Send ready
        bridge.send_sync({"type": "ready"})

        # Start async reader
        bridge.start_reader()

        # Run opencode session
        await _run_opencode_session(bridge, config)

    except Exception:
        logger.exception("Phone-home service error")
        tb = traceback.format_exc()
        with contextlib.suppress(Exception):
            await bridge.send({"type": "error", "message": tb})
        sys.exit(1)
    finally:
        bridge.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    asyncio.run(_async_main())
