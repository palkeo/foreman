"""Phone-home service: connects to foreman, runs Claude Agent SDK.

1. Reads /etc/foreman-secret for connection info
2. Opens TCP connection to foreman's channel server
3. Authenticates, receives config, starts Claude SDK client
4. Bridges SDK messages to/from foreman over TCP
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import socket
import sys
import time
from pathlib import Path

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    TextBlock,
    UserMessage,
)

logger = logging.getLogger(__name__)

SECRET_PATH = Path("/etc/foreman-secret")


def _format_assistant_message(message: AssistantMessage) -> str:
    """Extract readable text from AssistantMessage content blocks."""
    parts = []
    for block in message.content:
        if isinstance(block, TextBlock):
            parts.append(block.text)
        # Ignore ToolUseBlock - we only care about text content
    return " ".join(parts) if parts else ""


_COMPACTION_MARKER = "This session is being continued from a previous conversation"


def _is_context_compaction(message: UserMessage) -> bool:
    """Detect the SDK's automatic context window compaction message.

    When the conversation exceeds the context window, the SDK injects a
    UserMessage with a TextBlock summarising the conversation so far.
    """
    if isinstance(message.content, str):
        return message.content.startswith(_COMPACTION_MARKER)
    for block in message.content:
        if isinstance(block, TextBlock) and block.text.startswith(_COMPACTION_MARKER):
            return True
    return False


def _is_tool_result(message: UserMessage) -> bool:
    """Check if a UserMessage is a tool result (sent after every tool call)."""
    return message.tool_use_result is not None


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


async def _forward_sdk(client: ClaudeSDKClient, bridge: TCPBridge) -> None:
    """Read SDK responses, forward to foreman."""
    while True:
        async for message in client.receive_response():
            if isinstance(message, ResultMessage):
                logger.info("Response complete: %s", message)
                await bridge.send(
                    {
                        "type": "final_message",
                        "message": message.result,
                        "num_turns": message.num_turns,
                        "total_cost_usd": message.total_cost_usd,
                        "duration_ms": message.duration_ms,
                        "duration_api_ms": message.duration_api_ms,
                        "usage": message.usage,
                    }
                )
            elif isinstance(message, AssistantMessage):
                logger.info("Assistant: %s", message)
                # Forward assistant messages as "thoughts"
                formatted_text = _format_assistant_message(message)
                if formatted_text:
                    await bridge.send(
                        {
                            "type": "intermediate_message",
                            "message": formatted_text,
                        }
                    )
            elif isinstance(message, UserMessage):
                if _is_context_compaction(message):
                    logger.warning("Context compaction detected")
                    await bridge.send({"type": "context_compaction"})
                elif _is_tool_result(message):
                    pass  # Tool results are noisy, silently ignore.
                else:
                    logger.info("Unhandled UserMessage: %s", message)
            else:
                logger.info("Unhandled SDK message: %s", message)


async def _forward_foreman(client: ClaudeSDKClient, bridge: TCPBridge) -> None:
    """Read foreman messages, forward to SDK."""
    while True:
        msg = await bridge.recv()
        if msg.get("type") == "message":
            await client.query(msg["content"])
        else:
            logger.error("Unknown message type: %s", msg.get("type"))


async def _run_sdk_session(bridge: TCPBridge, config: dict) -> None:
    """Run the Claude SDK client, bridging messages to/from foreman."""
    system_prompt = config.get("system_prompt")

    def _on_stderr(line: str) -> None:
        logger.info("[claude stderr] %s", line.rstrip("\n"))

    options = ClaudeAgentOptions(
        model="claude-opus-4-6",
        system_prompt=system_prompt,
        permission_mode="bypassPermissions",
        # Load skills from ~/.claude/skills/ (user) and .claude/skills/ (project).
        # https://platform.claude.com/docs/en/agent-sdk/skills
        setting_sources=["user", "project"],
        # Forward Claude CLI stderr to our logger for debugging.
        stderr=_on_stderr,
        # These tools require interactive UI confirmation that doesn't exist
        # in Foreman's non-interactive environment.  EnterPlanMode puts the
        # agent into a mode it can never exit (ExitPlanMode always fails),
        # and AskUserQuestion blocks waiting for a UI prompt that never
        # appears.
        disallowed_tools=["EnterPlanMode", "ExitPlanMode", "AskUserQuestion"],
        # Background agents (Task tool) can produce large outputs (diffs,
        # test results, code reviews).  The default 1 MB buffer is too small
        # and causes the session to crash when reading their results.
        max_buffer_size=16 * 1024 * 1024,  # 16 MB
    )

    try:
        async with ClaudeSDKClient(options=options) as client:
            sdk_task = asyncio.create_task(_forward_sdk(client, bridge))
            foreman_task = asyncio.create_task(_forward_foreman(client, bridge))

            done, pending = await asyncio.wait(
                [sdk_task, foreman_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            logger.warning("A task completed. done=%r, pending=%r", done, pending)
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            for task in done:
                task.result()

    except Exception as e:
        logger.exception("SDK session error")
        await bridge.send({"type": "error", "message": str(e)})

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

        # Run SDK session
        await _run_sdk_session(bridge, config)

    except Exception as e:
        logger.exception("Phone-home service error")
        with contextlib.suppress(Exception):
            await bridge.send({"type": "error", "message": str(e)})
        sys.exit(1)
    finally:
        bridge.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    asyncio.run(_async_main())
