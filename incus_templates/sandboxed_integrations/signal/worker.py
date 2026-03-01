"""Signal sandbox worker: bridges Signal messages to the foreman sandbox protocol.

Runs inside an Incus container as a systemd service.  On boot:
1. Reads /etc/foreman-sandbox for TCP connection info (host, port, secret)
2. Connects back to the sandboxed integration over TCP
3. Authenticates, receives init settings, sends ready
4. Connects to the local signal-cli-rest-api websocket (ws://127.0.0.1:8080)
5. Bridges messages bidirectionally using the sandbox JSON-lines protocol

The signal-cli-rest-api service runs inside the same container (managed by
systemd).  No external signal service is needed.

Settings (passed via init message):
    phone_number:           Bot's phone number (e.g. "+1234567890")
    allowed_senders:        List of senders allowed to DM the bot
                            (phone numbers like "+1234567890" or Signal
                            UUIDs like "7670764e-7eb2-4028-8543-1d882ea2b034"
                            — contacts with private phone numbers are only
                            reachable by UUID)
    allowed_group_ids:      List of Signal group IDs the bot may respond in
    max_file_size:          Maximum file size in bytes for attachment relay
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import mimetypes
import os
import re
import socket
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from signal_format import markdown_to_signal, split_styled

logger = logging.getLogger(__name__)

SECRET_PATH = Path("/etc/foreman-sandbox")

SIGNAL_API = "http://127.0.0.1:8080"

# Directory for downloaded/uploaded attachments (shared convention with the host).
UPLOADS_DIR = "/tmp/foreman_uploads"

# Regex matching local paths under UPLOADS_DIR in message content.
_LOCAL_PATH_RE = re.compile(re.escape(UPLOADS_DIR) + r'/[^\s)"<>]+')


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


SIGNAL_CLI_CONFIG = "/var/lib/signal-cli"


# ---------------------------------------------------------------------------
# Connection info
# ---------------------------------------------------------------------------


def _read_secret() -> dict:
    """Read connection info from /etc/foreman-sandbox.

    Retries every 0.1s for up to 30s.  The host pushes this file after
    starting the instance.
    """
    deadline = time.monotonic() + 30
    while True:
        try:
            return json.loads(SECRET_PATH.read_text())
        except Exception:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


# ---------------------------------------------------------------------------
# TCP bridge to foreman (sandboxed integration protocol)
# ---------------------------------------------------------------------------


class TCPBridge:
    """Manages the TCP connection to the foreman sandboxed integration."""

    def __init__(self, host: str, port: int, connect_timeout: float = 30.0) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.settimeout(connect_timeout)
        try:
            self._sock.connect((host, port))
        except BaseException:
            self._sock.close()
            raise
        self._sock.settimeout(None)
        logger.info("Connected to foreman at %s:%d", host, port)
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
        loop = asyncio.get_running_loop()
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
        self._reader_task = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        """Read lines from TCP in a thread, push to asyncio queue."""
        loop = asyncio.get_running_loop()
        while True:
            line = await loop.run_in_executor(None, self._rfile.readline)
            if not line:
                logger.warning("TCP connection closed by foreman")
                await self._recv_queue.put({"type": "_eof"})
                return
            try:
                msg = json.loads(line.strip())
                logger.debug("Received: type=%s", msg.get("type", "?"))
                await self._recv_queue.put(msg)
            except json.JSONDecodeError:
                logger.warning("Invalid JSON from foreman: %r", line[:200])

    def close(self) -> None:
        """Shutdown and close the TCP connection."""
        logger.info("Closing TCP connection")
        if self._reader_task is not None:
            self._reader_task.cancel()
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        self._sock.close()


# ---------------------------------------------------------------------------
# Signal worker
# ---------------------------------------------------------------------------


class SignalWorker:
    """Bridges Signal messages to the foreman sandbox protocol over TCP."""

    def __init__(self, bridge: TCPBridge, settings: dict) -> None:
        self.bridge = bridge
        self.phone_number = settings["phone_number"]
        self.max_file_size = int(settings["max_file_size"])
        # Whitelists -- empty means *nobody* is allowed for that category.
        # allowed_senders can contain phone numbers ("+1234567890") or Signal
        # UUIDs ("7670764e-...") — contacts with private phone numbers are
        # only identifiable by UUID.
        self.allowed_senders: set[str] = set(settings.get("allowed_senders", []))
        self.allowed_group_ids: set[str] = set(settings.get("allowed_group_ids", []))
        if not self.allowed_senders and not self.allowed_group_ids:
            logger.warning(
                "Both allowed_senders and allowed_group_ids are empty "
                "-- the bot will ignore ALL messages"
            )
        self._active_sessions: dict[tuple[str, ...], bool] = {}
        self._session = None  # aiohttp.ClientSession, set in start

    # -- Whitelist -----------------------------------------------------------

    def _is_allowed(self, source: str, group_id: str) -> bool:
        """Check if the message source is whitelisted."""
        if group_id:
            return group_id in self.allowed_group_ids
        return source in self.allowed_senders

    # -- Signal API helpers --------------------------------------------------

    async def _download_attachment(
        self, attachment_id: str, filename: str
    ) -> dict | None:
        """Download an attachment from signal-cli-rest-api to UPLOADS_DIR."""
        # Sanitize filename.
        filename = os.path.basename(filename) or "attachment"

        url = f"{SIGNAL_API}/v1/attachments/{attachment_id}"
        try:
            async with self._session.get(url) as resp:
                if resp.status != 200:
                    logger.warning(
                        "Failed to download attachment %s: HTTP %d",
                        attachment_id,
                        resp.status,
                    )
                    return None

                # Check size before reading the full body.
                content_length = resp.content_length
                if content_length and content_length > self.max_file_size:
                    logger.warning(
                        "Attachment %s too large (%d bytes), skipping",
                        attachment_id,
                        content_length,
                    )
                    return None

                data = await resp.read()
                if len(data) > self.max_file_size:
                    logger.warning(
                        "Attachment %s too large (%d bytes), skipping",
                        attachment_id,
                        len(data),
                    )
                    return None

            unique_id = uuid.uuid4().hex[:12]
            dir_path = os.path.join(UPLOADS_DIR, unique_id)
            os.makedirs(dir_path, exist_ok=True)
            local_path = os.path.join(dir_path, filename)

            with open(local_path, "wb") as f:
                f.write(data)

            logger.info("Downloaded attachment %s to %s", attachment_id, local_path)
            return {"filename": filename, "path": local_path}
        except Exception:
            logger.exception("Failed to download attachment %s", attachment_id)
            return None

    async def _send_signal_message(
        self,
        recipient: str,
        text: str,
        *,
        is_group: bool = False,
        text_styles: list[str] | None = None,
        attachment_paths: list[str] | None = None,
    ) -> None:
        """Send a message via signal-cli with optional text styles.

        Calls the signal-cli CLI directly so we can pass explicit
        ``--text-style start:length:STYLE`` body-range arguments.
        """
        cmd: list[str] = [
            "signal-cli",
            "--config",
            SIGNAL_CLI_CONFIG,
            "-a",
            self.phone_number,
            "send",
            "-m",
            text,
        ]
        # Recipient MUST come before variadic flags (--text-style, -a)
        # because signal-cli's picocli parser will otherwise consume the
        # recipient phone number as part of the preceding variadic option.
        if is_group:
            cmd.extend(["-g", recipient])
        else:
            cmd.append(recipient)
        if text_styles:
            for style in text_styles:
                cmd.extend(["--text-style", style])
        if attachment_paths:
            for path in attachment_paths:
                cmd.extend(["-a", path])

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            if proc.returncode != 0:
                logger.warning(
                    "signal-cli send failed (rc=%d): %s",
                    proc.returncode,
                    stderr.decode()[:500],
                )
            else:
                logger.debug("Sent message to %s via signal-cli", recipient)
        except Exception:
            logger.exception("Failed to send message to %s", recipient)

    # -- Incoming messages ---------------------------------------------------

    async def _on_signal_message(self, raw: dict) -> None:
        """Handle an incoming Signal message from the websocket."""
        envelope = raw.get("envelope", {})
        source = envelope.get("sourceNumber") or envelope.get("source") or ""
        source_name = envelope.get("sourceName") or source

        logger.info(
            "Signal message from %s (type keys: %s)",
            source or "(unknown)",
            ", ".join(envelope.keys()),
        )

        # Skip messages from the bot itself (linked devices echo outgoing
        # messages back on the websocket, which would cause an infinite loop).
        if source == self.phone_number:
            logger.debug("Ignoring own message from %s", source)
            return

        data_msg = envelope.get("dataMessage")
        if not data_msg:
            # Could be a receipt, typing indicator, etc. -- ignore.
            logger.debug(
                "No dataMessage in envelope, ignoring (keys: %s)",
                list(envelope.keys()),
            )
            return

        text = data_msg.get("message") or ""
        group_info = data_msg.get("groupInfo") or {}
        group_id = group_info.get("groupId") or ""

        if not self._is_allowed(source, group_id):
            logger.warning(
                "Dropping message from %s in group %s (not whitelisted)",
                source,
                group_id or "(dm)",
            )
            return

        # -- Download attachments -------------------------------------------
        parts: list[str] = []
        attachments = data_msg.get("attachments") or []
        for att in attachments:
            att_id = att.get("id")
            if not att_id:
                continue
            filename = att.get("filename") or f"attachment.{_guess_ext(att)}"
            size = att.get("size", 0)
            if size and size > self.max_file_size:
                logger.warning("Attachment too large (%d bytes), skipping", size)
                continue
            result = await self._download_attachment(att_id, filename)
            if result:
                parts.append(f"[{result['filename']}]({result['path']})")

        if text:
            parts.append(text)

        content = "\n".join(parts) if parts else ""
        if not content.strip():
            return

        # -- Determine session key ------------------------------------------
        if group_id:
            key = ("signal", "group", str(group_id))
        else:
            key = ("signal", "dm", source)

        timestamp = datetime.now(tz=UTC).isoformat()

        reply_handle = {
            "source": source,
            "group_id": group_id,
        }

        if key not in self._active_sessions:
            self._active_sessions[key] = True
            logger.info("Requesting new session for key %s", key)
            await self.bridge.send(
                {
                    "type": "create_session",
                    "key": list(key),
                    "reply_handle": reply_handle,
                }
            )

        await self.bridge.send(
            {
                "type": "user_message",
                "key": list(key),
                "message": {
                    "author": source_name,
                    "content": content,
                    "timestamp": timestamp,
                },
            }
        )

    # -- Outgoing messages ---------------------------------------------------

    async def handle_agent_message(self, msg: dict) -> None:
        """Send an agent reply back to Signal, including any file attachments."""
        content = msg.get("content", "")
        key = tuple(msg.get("key", []))
        if not content:
            return

        if key not in self._active_sessions:
            logger.warning("Ignoring agent_message for unknown session: %s", key)
            return

        if len(key) < 3:
            logger.warning("Cannot determine recipient from key: %s", key)
            return

        is_group = key[1] == "group"
        recipient = key[2]

        # Extract local file references and collect attachment paths.
        raw_paths = _LOCAL_PATH_RE.findall(content)
        att_paths: list[str] = []
        for file_path in raw_paths:
            safe = os.path.normpath(file_path)
            if not safe.startswith(UPLOADS_DIR + "/"):
                continue
            if not os.path.isfile(safe):
                continue
            try:
                # Remove the file reference from the text.
                link_re = re.compile(r"\[[^\]]*\]\(" + re.escape(file_path) + r"\)")
                content = link_re.sub("", content)
                content = content.replace(file_path, "")

                file_size = os.path.getsize(safe)
                if file_size > self.max_file_size:
                    logger.warning("File %s too large, skipping", safe)
                    continue

                att_paths.append(safe)
            except Exception:
                logger.exception("Failed to prepare file %s", safe)

        content = content.strip()

        # Convert markdown to plain text + Signal body ranges.
        text, styles = markdown_to_signal(content)

        # Send attachments (if any) -- possibly with text on the first one.
        if att_paths:
            # Signal allows text + attachments in one message.
            await self._send_signal_message(
                recipient,
                text,
                is_group=is_group,
                text_styles=styles or None,
                attachment_paths=att_paths,
            )
        elif text:
            for chunk_text, chunk_styles in split_styled(text, styles):
                await self._send_signal_message(
                    recipient,
                    chunk_text,
                    is_group=is_group,
                    text_styles=chunk_styles or None,
                )

    # -- Request/response handlers -------------------------------------------

    async def handle_fetch_context(self, msg: dict) -> None:
        """Return empty context (Signal has no message history API)."""
        await self.bridge.send(
            {
                "type": "fetch_context_response",
                "req_id": msg["req_id"],
                "messages": [],
                "sync_token": "",
            }
        )

    async def handle_prompt_vars(self, msg: dict) -> None:
        """Return prompt variables describing the Signal chat."""
        key = tuple(msg.get("key", []))

        if len(key) >= 2 and key[1] == "group":
            chat_type = "group chat"
        else:
            chat_type = "direct message"
        chat_id = key[2] if len(key) >= 3 else "unknown"

        prompt = (
            f"You are responding in a Signal {chat_type}.\n"
            f"Chat ID: {chat_id}\n"
            f"Bot phone number: {self.phone_number}\n"
            "Reply concisely. Users interact via short messages.\n"
        )
        if chat_type == "group chat":
            prompt += (
                "IMPORTANT: You are in a multi-user chat. Not every message is directed at you or requires your input. "  # noqa: E501
                "If a message is not relevant to you (e.g. users talking to each other, off-topic chatter, "  # noqa: E501
                "or someone explicitly asking you to be quiet), respond with exactly NO_RESPONSE and nothing else. "  # noqa: E501
                'Do NOT explain why you are not responding. Just output "NO_RESPONSE".\n'  # noqa: E501
            )
        prompt += (
            "\n"
            f"Images and files shared by users are downloaded to {UPLOADS_DIR}/ "
            "inside your container. Message content references them as local paths "
            f"(e.g. [image.png]({UPLOADS_DIR}/abc123/image.png)). "
            "You can read these files directly.\n"
            f"To share files or images back, write them under {UPLOADS_DIR}/ "
            "and reference them in your reply using the same markdown format "
            f"(e.g. [chart.png]({UPLOADS_DIR}/chart.png)). "
            "They will be automatically sent to the Signal chat."
        )
        await self.bridge.send(
            {
                "type": "prompt_vars_response",
                "req_id": msg["req_id"],
                "vars": {"integration_prompt": prompt},
            }
        )

    # -- Command loop (messages from foreman) --------------------------------

    async def run_commands(self) -> None:
        """Read commands from foreman and dispatch them."""
        while True:
            msg = await self.bridge.recv()
            msg_type = msg.get("type", "")

            if msg_type == "_eof":
                logger.warning("Foreman disconnected")
                break
            elif msg_type == "agent_message":
                await self.handle_agent_message(msg)
            elif msg_type == "fetch_context":
                await self.handle_fetch_context(msg)
            elif msg_type == "prompt_vars":
                await self.handle_prompt_vars(msg)
            elif msg_type == "session_started":
                key = tuple(msg["key"])
                self._active_sessions[key] = True
                logger.info("Session started for key %s", key)
            elif msg_type == "session_ended":
                key = tuple(msg["key"])
                self._active_sessions.pop(key, None)
                logger.info("Session ended for key %s", key)
            elif msg_type == "shutdown":
                logger.info("Shutdown requested by foreman")
                break
            else:
                logger.warning("Unknown command type: %s", msg_type)

    # -- Signal message poller ------------------------------------------------

    async def run_signal_listener(self) -> None:
        """Poll for incoming Signal messages via the REST API."""
        # Wait for signal-cli-rest-api to be healthy before polling.
        # This runs as its own task so it doesn't block the command loop.
        await _wait_for_signal_api(self._session)

        url = f"{SIGNAL_API}/v1/receive/{self.phone_number}"
        logger.info("Polling for messages: %s", url)

        while True:
            try:
                async with self._session.get(url) as resp:
                    if resp.status == 200:
                        messages = await resp.json(content_type=None)
                        for msg in messages:
                            try:
                                await self._on_signal_message(msg)
                            except Exception:
                                logger.exception("Error handling signal message")
                    elif resp.status != 204:
                        body = await resp.text()
                        logger.warning(
                            "Receive returned HTTP %d: %s",
                            resp.status,
                            body[:200],
                        )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Signal receive poll error")

            await asyncio.sleep(1)


def _guess_ext(attachment: dict) -> str:
    """Guess file extension from attachment content type."""
    ct = attachment.get("contentType", "")
    ext = mimetypes.guess_extension(ct)
    if ext:
        return ext.lstrip(".")
    return "bin"


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


async def _async_main() -> None:
    """Connect to foreman, authenticate, run Signal worker."""
    import aiohttp

    secret_info = _read_secret()
    host = secret_info["host"]
    port = secret_info["port"]
    secret = secret_info["secret"]

    bridge = TCPBridge(host, port)

    try:
        # -- Auth handshake --------------------------------------------------
        logger.info("Authenticating with foreman")
        bridge.send_sync({"type": "auth", "secret": secret})
        reply = bridge.recv_sync(timeout=10.0)
        if reply.get("type") != "auth_ok":
            logger.error("Auth failed: %s", reply)
            raise RuntimeError(f"Auth failed: {reply}")
        logger.info("Authenticated")

        # -- Wait for init ---------------------------------------------------
        init_msg = bridge.recv_sync(timeout=30.0)
        if init_msg.get("type") != "init":
            logger.error("Expected init, got: %s", init_msg.get("type"))
            raise RuntimeError(f"Expected init, got: {init_msg}")
        settings = init_msg["settings"]
        logger.info("Received init with settings: %s", list(settings.keys()))

        # -- Prepare ---------------------------------------------------------
        os.makedirs(UPLOADS_DIR, exist_ok=True)
        bridge.start_reader()

        async with aiohttp.ClientSession() as session:
            worker = SignalWorker(bridge, settings)
            worker._session = session

            # -- Send ready --------------------------------------------------
            # Send ready before waiting for signal-cli-rest-api so foreman
            # doesn't time out.  The signal API is only needed for the
            # websocket listener, which will wait on its own.
            bridge.send_sync(
                {
                    "type": "ready",
                    "self_identifier": f"signal:{settings['phone_number']}",
                }
            )
            logger.info("Sent ready as signal:%s", settings["phone_number"])

            # -- Run until shutdown or disconnect ----------------------------
            # The signal websocket listener handles reconnects internally,
            # so we don't need to block on _wait_for_signal_api here.
            # The cmd_task must start immediately so foreman commands
            # (shutdown, etc.) are processed even while signal-cli-rest-api
            # is still starting up.
            listener_task = asyncio.create_task(worker.run_signal_listener())
            cmd_task = asyncio.create_task(worker.run_commands())

            done, pending = await asyncio.wait(
                [listener_task, cmd_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            for task in done:
                task.result()

    except Exception:
        logger.exception("Signal worker error")
        raise
    finally:
        bridge.close()


async def _wait_for_signal_api(session, interval: float = 2.0) -> None:
    """Wait for signal-cli-rest-api to be healthy.  Retries indefinitely."""
    attempts = 0
    while True:
        try:
            async with session.get(f"{SIGNAL_API}/v1/health") as resp:
                if 200 <= resp.status < 300:
                    logger.info("signal-cli-rest-api is healthy (HTTP %d)", resp.status)
                    return
                logger.warning(
                    "signal-cli-rest-api health check returned HTTP %d", resp.status
                )
        except Exception as exc:
            attempts += 1
            if attempts % 15 == 1:  # Log every ~30s
                logger.warning("signal-cli-rest-api not reachable yet: %s", exc)
        await asyncio.sleep(interval)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.DEBUG,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    asyncio.run(_async_main())
