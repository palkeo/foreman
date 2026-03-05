"""Matrix sandbox worker: bridges Matrix rooms to the foreman sandbox protocol.

Runs inside an Incus container as a systemd service.  On boot:
1. Reads /etc/foreman-sandbox for TCP connection info (host, port, secret)
2. Connects back to the sandboxed integration over TCP
3. Authenticates, receives init settings, sends ready
4. Runs matrix-nio in sync mode with E2E encryption
5. Bridges messages bidirectionally using the sandbox JSON-lines protocol

Uses matrix-nio[e2e] for full end-to-end encryption support, with a
persistent crypto store so sessions survive restarts.

Settings (passed via init message):
    homeserver_url:     Matrix homeserver URL (e.g. https://matrix.example.com)
    user_id:            Bot's full Matrix user ID (e.g. @bot:example.com)
    access_token:       Access token (mutually exclusive with password)
    device_id:          Device ID (required when using access_token)
    password:           Password (mutually exclusive with access_token)
    allowed_room_ids:   List of room IDs the bot may respond in
                        (empty = all joined rooms)
    bot_display_name:   Display name to match for mentions
                        (optional, derived from profile)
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

logger = logging.getLogger(__name__)

SECRET_PATH = Path("/etc/foreman-sandbox")

# Directory for downloaded/uploaded attachments (shared convention with the host).
UPLOADS_DIR = "/tmp/foreman_uploads"

# Persistent E2E crypto store.
CRYPTO_STORE_PATH = "/opt/foreman-sandbox-worker/crypto_store"

# Maximum characters per Matrix message (practical limit; Matrix has no hard cap
# but clients render long messages poorly).
MAX_MSG_LEN = 32000

# Regex matching local paths under UPLOADS_DIR in message content.
_LOCAL_PATH_RE = re.compile(re.escape(UPLOADS_DIR) + r'/[^\s)"<>]+')

# Matches the separator row of a markdown pipe table (e.g. "|---|---|---|").
_TABLE_SEP_RE = re.compile(
    r"^\|[\s:]*-+[\s:]*(\|[\s:]*-+[\s:]*)*\|?\s*$",
)

# Inline markdown patterns to strip when rendering cells as plain text
# inside code blocks (where formatting chars would show literally).
_MD_INLINE_STRIP = [
    (re.compile(r"\*\*(.+?)\*\*"), r"\1"),  # **bold**
    (re.compile(r"__(.+?)__"), r"\1"),  # __bold__
    (re.compile(r"\*(.+?)\*"), r"\1"),  # *italic*
    (re.compile(r"(?<!\w)_(.+?)_(?!\w)"), r"\1"),  # _italic_ (not some_var_name)
    (re.compile(r"`(.+?)`"), r"\1"),  # `code`
]


def _strip_md_inline(text: str) -> str:
    """Remove common markdown inline formatting from *text*."""
    for pat, repl in _MD_INLINE_STRIP:
        text = pat.sub(repl, text)
    return text


def _tables_to_codeblocks(text: str) -> str:
    """Convert markdown pipe tables to fenced code blocks.

    Element Android does not render HTML ``<table>`` tags — Android's
    ``Html.fromHtml()`` strips them and dumps cell text inline, making
    tables unreadable.  Converting tables to aligned monospace text
    inside fenced code blocks (rendered as ``<pre>``) works on *all*
    Matrix clients.
    """
    lines = text.split("\n")
    result: list[str] = []
    i = 0
    in_fenced = False

    while i < len(lines):
        # Track existing fenced code blocks so we don't mangle them.
        if lines[i].strip().startswith("```"):
            in_fenced = not in_fenced
            result.append(lines[i])
            i += 1
            continue

        # A pipe table requires at least a header row followed by a separator row.
        if (
            not in_fenced
            and i + 1 < len(lines)
            and lines[i].strip().startswith("|")
            and _TABLE_SEP_RE.match(lines[i + 1])
        ):
            # Collect contiguous table lines.
            table_lines = [lines[i], lines[i + 1]]
            j = i + 2
            while j < len(lines) and lines[j].strip().startswith("|"):
                table_lines.append(lines[j])
                j += 1

            # Parse cells (skip separator row).
            rows: list[list[str]] = []
            for tl in table_lines:
                if _TABLE_SEP_RE.match(tl):
                    continue
                cells = [
                    _strip_md_inline(c.strip())
                    for c in tl.strip().strip("|").split("|")
                ]
                rows.append(cells)

            if rows:
                num_cols = max(len(r) for r in rows)
                for r in rows:
                    while len(r) < num_cols:
                        r.append("")

                col_widths = [max(len(r[c]) for r in rows) for c in range(num_cols)]

                formatted: list[str] = []
                for ri, row in enumerate(rows):
                    line = "  ".join(
                        cell.ljust(col_widths[ci]) for ci, cell in enumerate(row)
                    )
                    formatted.append(line.rstrip())
                    if ri == 0:
                        formatted.append("  ".join("-" * w for w in col_widths))

                result.append("```")
                result.extend(formatted)
                result.append("```")

            i = j
        else:
            result.append(lines[i])
            i += 1

    return "\n".join(result)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _split_message(text: str) -> list[str]:
    """Split *text* into chunks that fit within a reasonable message limit."""
    if len(text) <= MAX_MSG_LEN:
        return [text]
    chunks: list[str] = []
    while text:
        if len(text) <= MAX_MSG_LEN:
            chunks.append(text)
            break
        cut = text.rfind("\n", 0, MAX_MSG_LEN)
        if cut <= 0:
            cut = MAX_MSG_LEN
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return chunks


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
# Matrix worker
# ---------------------------------------------------------------------------


class MatrixWorker:
    """Bridges Matrix rooms to the foreman sandbox protocol over TCP."""

    def __init__(self, bridge: TCPBridge, settings: dict) -> None:
        self.bridge = bridge
        self.homeserver_url = settings["homeserver_url"]
        self.user_id = settings["user_id"]
        self.access_token = settings.get("access_token")
        self.device_id = settings.get("device_id")
        self.password = settings.get("password")
        self.max_file_size = int(settings["max_file_size"])

        # Room whitelist (empty = respond in all joined rooms).
        self.allowed_room_ids: set[str] = set(settings.get("allowed_room_ids", []))

        # Bot display name for mention matching (set after login).
        self._bot_display_name: str = settings.get("bot_display_name", "")
        self._bot_localpart: str = ""  # e.g. "bot" from "@bot:example.com"

        self._active_sessions: dict[tuple[str, ...], bool] = {}
        self._client = None
        # Track which events we've processed to avoid replaying on restart.
        self._initial_sync_done = False

    # -- Matrix client lifecycle ---------------------------------------------

    async def start_client(self) -> None:
        """Create and start the matrix-nio async client with E2E encryption."""
        from nio import AsyncClient, AsyncClientConfig

        os.makedirs(CRYPTO_STORE_PATH, exist_ok=True)

        client_config = AsyncClientConfig(
            store_sync_tokens=True,
            encryption_enabled=True,
        )
        self._client = AsyncClient(
            self.homeserver_url,
            self.user_id,
            store_path=CRYPTO_STORE_PATH,
            config=client_config,
        )

        if self.access_token and self.device_id:
            self._client.access_token = self.access_token
            self._client.device_id = self.device_id
            self._client.user_id = self.user_id
            # Attempt to load the olm account from the crypto store.
            self._client.load_store()
            logger.info("Logged in with access token (device_id=%s)", self.device_id)
        elif self.password:
            from nio import LoginResponse

            resp = await self._client.login(self.password, device_name="foreman-matrix")
            if not isinstance(resp, LoginResponse):
                raise RuntimeError(f"Matrix login failed: {resp}")
            logger.info(
                "Logged in with password (device_id=%s, user_id=%s)",
                resp.device_id,
                resp.user_id,
            )
        else:
            raise RuntimeError(
                "Either (access_token + device_id) or password must be provided"
            )

        # Trust all devices (ignore_unverified_devices equivalent).
        # This is necessary for bots -- we send to all devices regardless.
        self._client.config = client_config

        # Parse bot localpart for mention matching.
        if self.user_id.startswith("@"):
            self._bot_localpart = self.user_id.split(":")[0][1:]

        # Register callbacks.
        from nio import (
            InviteMemberEvent,
            MegolmEvent,
            RoomEncryptedMedia,
            RoomMessageMedia,
            RoomMessageText,
        )

        self._client.add_event_callback(self._on_room_message, RoomMessageText)
        self._client.add_event_callback(self._on_room_message, RoomMessageMedia)
        self._client.add_event_callback(self._on_room_message, RoomEncryptedMedia)
        self._client.add_event_callback(self._on_megolm_event, MegolmEvent)
        self._client.add_event_callback(self._on_invite, InviteMemberEvent)

        # Do an initial sync to get current state without processing old messages.
        logger.info("Performing initial sync...")
        await self._client.sync(timeout=10000, full_state=True)
        self._initial_sync_done = True
        logger.info("Initial sync complete, now listening for new messages")

    async def stop_client(self) -> None:
        """Close the Matrix client."""
        if self._client is not None:
            await self._client.close()

    async def get_display_name(self) -> str:
        """Fetch the bot's display name from the homeserver."""
        from nio import ProfileGetDisplayNameResponse

        resp = await self._client.get_displayname(self.user_id)
        if isinstance(resp, ProfileGetDisplayNameResponse) and resp.displayname:
            return resp.displayname
        return self._bot_localpart or self.user_id

    # -- Sync loop -----------------------------------------------------------

    async def sync_forever(self) -> None:
        """Run the Matrix sync loop (receives events via callbacks)."""
        logger.info("Starting Matrix sync loop")
        await self._client.sync_forever(
            timeout=30000,
            since=self._client.next_batch,
        )

    # -- Event callbacks -----------------------------------------------------

    async def _on_invite(self, room, event) -> None:
        """Auto-join rooms we're invited to."""
        if event.state_key != self.user_id:
            return

        logger.info(
            "Invited to room %s by %s, auto-joining", room.room_id, event.sender
        )
        await self._client.join(room.room_id)

    async def _on_megolm_event(self, room, event) -> None:
        """Handle encrypted messages we couldn't decrypt."""
        logger.warning(
            "Could not decrypt message in %s from %s (session_id=%s)",
            room.room_id,
            event.sender,
            getattr(event, "session_id", "?"),
        )

    async def _on_room_message(self, room, event) -> None:
        """Handle an incoming room message (text or media)."""
        if not self._initial_sync_done:
            return

        # Ignore our own messages.
        if event.sender == self.user_id:
            return

        # Room whitelist check.
        if self.allowed_room_ids and room.room_id not in self.allowed_room_ids:
            logger.info("Room %s not allowed, ignoring. Event %s", room.room_id, event)
            return

        # Detect mentions and extract body.
        from nio import RoomEncryptedMedia, RoomMessageMedia, RoomMessageText

        body = ""
        if isinstance(event, (RoomMessageText, RoomMessageMedia, RoomEncryptedMedia)):
            body = event.body or ""

        is_mention = self._is_mention(body, getattr(event, "formatted_body", ""))

        # Session key: room-level.
        key = ("matrix", room.room_id)
        has_session = key in self._active_sessions

        logger.info(
            "Room %s: message from %s (type=%s, mention=%s, active_session=%s)",
            room.room_id,
            event.sender,
            type(event).__name__,
            is_mention,
            has_session,
        )

        # Mentions start a session, but once a session is active
        # it receives ALL messages in the room.
        if not has_session and not is_mention:
            logger.info("No active session and no mention, ignoring message")
            return

        # Build content with attachments.
        parts: list[str] = []

        # Download media attachments (both unencrypted and encrypted).
        if isinstance(event, (RoomMessageMedia, RoomEncryptedMedia)):
            att = await self._download_attachment(event, room)
            if att:
                parts.append(f"[{att['filename']}]({att['path']})")

        if body:
            parts.append(body)

        content = "\n".join(parts) if parts else ""
        if not content.strip():
            logger.debug("Empty content after processing, ignoring message")
            return

        timestamp = datetime.now(tz=UTC).isoformat()
        author_name = room.user_name(event.sender) or event.sender

        reply_handle = {
            "room_id": room.room_id,
        }

        if key not in self._active_sessions:
            self._active_sessions[key] = True
            logger.info(
                "Requesting new session for room %s (triggered by mention from %s)",
                room.room_id,
                author_name,
            )
            await self.bridge.send(
                {
                    "type": "create_session",
                    "key": list(key),
                    "reply_handle": reply_handle,
                }
            )

        logger.info(
            "Forwarding message from %s to session (room %s, %d chars)",
            author_name,
            room.room_id,
            len(content),
        )
        await self.bridge.send(
            {
                "type": "user_message",
                "key": list(key),
                "message": {
                    "author": author_name,
                    "content": content,
                    "timestamp": timestamp,
                },
            }
        )

    # -- Mention detection ---------------------------------------------------

    def _is_mention(self, body: str, formatted_body: str | None = None) -> bool:
        """Check if the message mentions our bot."""
        # Check for full user ID mention: @bot:server.com
        if self.user_id in body:
            return True

        # Check localpart mention (e.g., "bot" or "@bot").
        if self._bot_localpart:
            # Match @localpart or just the localpart at word boundary.
            pattern = rf"(?:^|\s)@?{re.escape(self._bot_localpart)}(?:\s|$|[,.:!?])"
            if re.search(pattern, body, re.IGNORECASE):
                return True

        # Check display name mention.
        if self._bot_display_name and self._bot_display_name.lower() in body.lower():
            return True

        # Check HTML formatted_body for Matrix mention link.
        if formatted_body:
            mention_url = f"https://matrix.to/#/{self.user_id}"
            if mention_url in formatted_body:
                return True

        return False

    # -- Attachment download -------------------------------------------------

    async def _download_attachment(self, event, room) -> dict | None:
        """Download a media attachment from Matrix.

        Handles both unencrypted media (``RoomMessageMedia`` with a plain
        ``url``) and encrypted media (``RoomEncryptedMedia`` with ``url``,
        ``key``, ``hashes``, ``iv`` attributes).
        """
        from nio import DownloadResponse, RoomEncryptedMedia

        try:
            filename = getattr(event, "body", "attachment") or "attachment"
            filename = os.path.basename(filename)
            if not filename:
                filename = "attachment"

            # Check file size if available.
            source = getattr(event, "source", None) or {}
            content_block = source.get("content", {})
            info = content_block.get("info", {})
            size = info.get("size", 0)
            if size and size > self.max_file_size:
                logger.warning(
                    "File %s too large (%d bytes), skipping",
                    filename,
                    size,
                )
                return None

            url = getattr(event, "url", None)
            if not url:
                logger.warning("No media URL found in event")
                return None

            resp = await self._client.download(mxc=url)
            if not isinstance(resp, DownloadResponse):
                logger.warning("Failed to download %s: %s", filename, resp)
                return None

            data = resp.body

            # RoomEncryptedMedia events carry decryption params as attributes.
            if isinstance(event, RoomEncryptedMedia):
                from nio.crypto import decrypt_attachment

                enc_key = getattr(event, "key", {})
                enc_hashes = getattr(event, "hashes", {})
                enc_iv = getattr(event, "iv", "")
                if enc_key and enc_hashes and enc_iv:
                    data = decrypt_attachment(
                        data,
                        enc_key["k"],
                        enc_hashes["sha256"],
                        enc_iv,
                    )

            unique_id = uuid.uuid4().hex[:12]
            dir_path = os.path.join(UPLOADS_DIR, unique_id)
            os.makedirs(dir_path, exist_ok=True)
            local_path = os.path.join(dir_path, filename)

            with open(local_path, "wb") as f:
                f.write(data)

            logger.info(
                "Downloaded %s to %s (%d bytes)",
                filename,
                local_path,
                len(data),
            )
            return {"filename": filename, "path": local_path}

        except Exception:
            logger.exception("Failed to download attachment")
            return None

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

    # -- Outgoing messages ---------------------------------------------------

    async def handle_agent_message(self, msg: dict) -> None:
        """Send an agent reply back to a Matrix room, including any file attachments."""
        content = msg.get("content", "")
        key = tuple(msg.get("key", []))
        if not content:
            return

        if key not in self._active_sessions:
            logger.warning("Ignoring agent_message for unknown session: %s", key)
            return

        if len(key) < 2:
            logger.warning("Cannot determine room_id from key: %s", key)
            return
        room_id = key[1]

        # Extract and send file attachments.
        file_paths = _LOCAL_PATH_RE.findall(content)
        for file_path in file_paths:
            safe = os.path.normpath(file_path)
            if not safe.startswith(UPLOADS_DIR + "/"):
                continue
            if not os.path.isfile(safe):
                continue
            try:
                # Strip markdown link syntax.
                link_re = re.compile(r"\[[^\]]*\]\(" + re.escape(file_path) + r"\)")
                content = link_re.sub("", content)
                content = content.replace(file_path, "")
                await self._send_file(room_id, safe)
            except Exception:
                logger.exception("Failed to send file %s", safe)

        # Send remaining text.
        content = content.strip()
        if content:
            try:
                # NOTE: Splitting happens on raw text before markdown
                # rendering.  If a chunk boundary falls inside a fenced
                # code block or table, each chunk will be rendered
                # independently which may produce malformed HTML.
                # Acceptable given the rarity of messages > MAX_MSG_LEN.
                for chunk in _split_message(content):
                    await self._send_text(room_id, chunk)
            except Exception:
                logger.exception("Failed to send message to room %s", room_id)

    async def _send_text(self, room_id: str, text: str) -> None:
        """Send a text message to a Matrix room.

        Converts markdown in *text* to HTML so that Element (and other
        Matrix clients) render rich formatting instead of showing raw
        markdown source.

        Pipe tables are pre-converted to fenced code blocks because
        Element Android does not render HTML ``<table>`` tags (Android's
        ``Html.fromHtml()`` strips them).

        The input text comes from the foreman agent (trusted), so we do
        not sanitize the resulting HTML beyond what ``markdown`` produces.
        """
        import markdown as md
        from nio import RoomSendResponse

        text = _tables_to_codeblocks(text)

        html_body = md.markdown(
            text,
            extensions=["fenced_code", "nl2br", "sane_lists"],
        )

        content = {
            "msgtype": "m.text",
            "body": text,
            "format": "org.matrix.custom.html",
            "formatted_body": html_body,
        }
        resp = await self._client.room_send(
            room_id=room_id,
            message_type="m.room.message",
            content=content,
            ignore_unverified_devices=True,
        )
        if not isinstance(resp, RoomSendResponse):
            logger.warning("Failed to send text to %s: %s", room_id, resp)
        else:
            logger.debug("Sent text to %s (event_id=%s)", room_id, resp.event_id)

    async def _send_file(self, room_id: str, file_path: str) -> None:
        """Upload and send a file to a Matrix room.

        In encrypted rooms, the file is encrypted client-side before upload
        and the event uses a ``file`` field instead of ``url``.
        """
        from nio import UploadResponse

        filename = os.path.basename(file_path)
        mime_type = mimetypes.guess_type(file_path)[0] or "application/octet-stream"
        file_size = os.path.getsize(file_path)

        # Check if the room is encrypted.
        room = self._client.rooms.get(room_id)
        is_encrypted = room.encrypted if room else False

        if is_encrypted:
            # Encrypt the file client-side before uploading.
            from nio.crypto import encrypt_attachment

            with open(file_path, "rb") as f:
                plaintext = f.read()

            ciphertext, file_keys = encrypt_attachment(plaintext)

            import io

            resp, _keys = await self._client.upload(
                io.BytesIO(ciphertext),
                content_type="application/octet-stream",
                filename=filename,
                filesize=len(ciphertext),
            )

            if not isinstance(resp, UploadResponse):
                logger.warning("Failed to upload %s: %s", filename, resp)
                return

            # Build encrypted file descriptor per Matrix spec.
            file_field = {
                "url": resp.content_uri,
                "key": file_keys["key"],
                "iv": file_keys["iv"],
                "hashes": file_keys["hashes"],
                "v": file_keys.get("v", "v2"),
            }
        else:
            # Unencrypted upload.
            with open(file_path, "rb") as f:
                resp, _keys = await self._client.upload(
                    f,
                    content_type=mime_type,
                    filename=filename,
                    filesize=file_size,
                )

            if not isinstance(resp, UploadResponse):
                logger.warning("Failed to upload %s: %s", filename, resp)
                return

            file_field = None

        # Determine message type based on MIME.
        if mime_type.startswith("image/"):
            msgtype = "m.image"
        elif mime_type.startswith("video/"):
            msgtype = "m.video"
        elif mime_type.startswith("audio/"):
            msgtype = "m.audio"
        else:
            msgtype = "m.file"

        content = {
            "msgtype": msgtype,
            "body": filename,
            "info": {
                "mimetype": mime_type,
                "size": file_size,
            },
        }

        if file_field:
            # Encrypted: use "file" field instead of "url".
            content["file"] = file_field
        else:
            # Unencrypted: use plain "url".
            content["url"] = resp.content_uri

        await self._client.room_send(
            room_id=room_id,
            message_type="m.room.message",
            content=content,
            ignore_unverified_devices=True,
        )
        logger.info("Sent file %s to room %s", filename, room_id)

    # -- Request/response handlers -------------------------------------------

    async def handle_fetch_context(self, msg: dict) -> None:
        """Fetch room message history and return it."""
        from nio import RoomMessagesResponse, RoomMessageText

        key = tuple(msg.get("key", []))
        room_id = key[1] if len(key) >= 2 else ""
        messages: list[dict] = []

        if room_id and self._client:
            try:
                resp = await self._client.room_messages(
                    room_id,
                    start=self._client.next_batch,
                    limit=50,
                )
                if isinstance(resp, RoomMessagesResponse):
                    for event in reversed(resp.chunk):
                        if isinstance(event, RoomMessageText):
                            author = event.sender
                            # Try to get display name.
                            room = self._client.rooms.get(room_id)
                            if room:
                                author = room.user_name(event.sender) or event.sender
                            messages.append(
                                {
                                    "author": author,
                                    "content": event.body,
                                    "timestamp": datetime.fromtimestamp(
                                        event.server_timestamp / 1000, tz=UTC
                                    ).isoformat(),
                                }
                            )
            except Exception:
                logger.exception("Failed to fetch room history for %s", room_id)

        await self.bridge.send(
            {
                "type": "fetch_context_response",
                "req_id": msg["req_id"],
                "messages": messages,
                "sync_token": self._client.next_batch if self._client else "",
            }
        )

    async def handle_prompt_vars(self, msg: dict) -> None:
        """Return prompt variables describing the Matrix room."""
        key = tuple(msg.get("key", []))
        room_id = key[1] if len(key) >= 2 else "unknown"

        # Try to get room name.
        room_name = room_id
        if self._client:
            room = self._client.rooms.get(room_id)
            if room:
                room_name = room.display_name or room.room_id

        # Matrix rooms are inherently multi-user (even DMs are rooms),
        # so we always include the NO_RESPONSE instruction.
        prompt = (
            f"You are responding in a Matrix room: {room_name}\n"
            f"Room ID: {room_id}\n"
            "You are a bot in this Matrix room. Users interact via messages.\n"
            "IMPORTANT: You are in a multi-user chat. Not every message is directed at you or requires your input. "  # noqa: E501
            "If a message is not relevant to you (e.g. users talking to each other, off-topic chatter, "  # noqa: E501
            "or someone explicitly asking you to be quiet), respond with exactly NO_RESPONSE and nothing else. "  # noqa: E501
            'Do NOT explain why you are not responding. Just output "NO_RESPONSE".\n\n'
            f"Images and files shared by users are downloaded to {UPLOADS_DIR}/ "
            "inside your container. Message content references them as local paths "
            f"(e.g. [image.png]({UPLOADS_DIR}/abc123/image.png)). "
            "You can read these files directly.\n"
            f"To share files or images back, write them under {UPLOADS_DIR}/ "
            "and reference them in your reply using the same markdown format "
            f"(e.g. [chart.png]({UPLOADS_DIR}/chart.png)). "
            "They will be automatically sent to the Matrix room."
        )
        await self.bridge.send(
            {
                "type": "prompt_vars_response",
                "req_id": msg["req_id"],
                "vars": {"integration_prompt": prompt},
            }
        )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


async def _async_main() -> None:
    """Connect to foreman, authenticate, run Matrix worker."""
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

        worker = MatrixWorker(bridge, settings)

        # Start the Matrix client (login + initial sync).
        await worker.start_client()

        # Get our display name for mention matching.
        display_name = await worker.get_display_name()
        worker._bot_display_name = display_name
        logger.info("Bot display name: %s", display_name)

        # -- Send ready ------------------------------------------------------
        bridge.send_sync(
            {
                "type": "ready",
                "self_identifier": f"matrix:{worker.user_id}",
            }
        )
        logger.info("Sent ready as matrix:%s", worker.user_id)

        # -- Run sync + commands concurrently --------------------------------
        try:
            sync_task = asyncio.create_task(worker.sync_forever())
            commands_task = asyncio.create_task(worker.run_commands())

            # Wait for either to finish (shutdown, disconnect, or error).
            done, pending = await asyncio.wait(
                [sync_task, commands_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            # Re-raise any exception from the completed task.
            for task in done:
                task.result()
        finally:
            await worker.stop_client()

    except Exception:
        logger.exception("Matrix worker error")
        raise
    finally:
        bridge.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.DEBUG,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    asyncio.run(_async_main())
