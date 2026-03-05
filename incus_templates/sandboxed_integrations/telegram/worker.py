"""Telegram sandbox worker: bridges Telegram messages to the foreman sandbox protocol.

Runs inside an Incus container as a systemd service.  On boot:
1. Reads /etc/foreman-sandbox for TCP connection info (host, port, secret)
2. Connects back to the sandboxed integration over TCP
3. Authenticates, receives init settings, sends ready
4. Runs python-telegram-bot in polling mode
5. Bridges messages bidirectionally using the sandbox JSON-lines protocol

The python-telegram-bot library talks directly to the Telegram Bot API over
HTTPS -- no sidecar services needed (unlike Signal).

Settings (passed via init message):
    bot_token:          Telegram bot token (from @BotFather)
    allowed_user_ids:   List of Telegram user IDs allowed to DM the bot
    allowed_group_ids:  List of Telegram group chat IDs the bot may respond in
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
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

# Maximum characters per Telegram message.
MAX_TG_MSG_LEN = 4096

# Regex matching local paths under UPLOADS_DIR in message content.
_LOCAL_PATH_RE = re.compile(re.escape(UPLOADS_DIR) + r'/[^\s)"<>]+')


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _split_message(text: str) -> list[str]:
    """Split *text* into chunks that fit within Telegram's message limit."""
    if len(text) <= MAX_TG_MSG_LEN:
        return [text]
    chunks: list[str] = []
    while text:
        if len(text) <= MAX_TG_MSG_LEN:
            chunks.append(text)
            break
        # Try to split on a newline boundary.
        cut = text.rfind("\n", 0, MAX_TG_MSG_LEN)
        if cut <= 0:
            cut = MAX_TG_MSG_LEN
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
# Telegram worker
# ---------------------------------------------------------------------------


class TelegramWorker:
    """Bridges Telegram to the foreman sandbox protocol over TCP."""

    def __init__(self, bridge: TCPBridge, settings: dict) -> None:
        self.bridge = bridge
        self.bot_token = settings["bot_token"]
        self.max_file_size = int(settings["max_file_size"])
        # Whitelists — empty means *nobody* is allowed for that category.
        self.allowed_user_ids: set[int] = {
            int(uid) for uid in settings.get("allowed_user_ids", [])
        }
        self.allowed_group_ids: set[int] = {
            int(gid) for gid in settings.get("allowed_group_ids", [])
        }
        self._active_sessions: dict[tuple[str, ...], bool] = {}
        self._app = None

    # -- Whitelist -----------------------------------------------------------

    def _is_allowed(self, chat_id: int, chat_type: str, user_id: int) -> bool:
        """Check if the message source is whitelisted."""
        if chat_type in ("group", "supergroup"):
            return chat_id in self.allowed_group_ids
        if chat_type == "private":
            return user_id in self.allowed_user_ids
        return False

    # -- Bot lifecycle -------------------------------------------------------

    async def start_bot(self) -> None:
        """Build and start the Telegram bot (non-blocking polling)."""
        from telegram.ext import Application, MessageHandler, filters

        self._app = Application.builder().token(self.bot_token).build()
        self._app.add_handler(
            MessageHandler(
                filters.ALL & ~filters.COMMAND & ~filters.StatusUpdate.ALL,
                self._on_telegram_message,
            )
        )
        await self._app.initialize()
        await self._app.start()
        await self._app.updater.start_polling(drop_pending_updates=True)
        logger.info("Telegram bot polling started")

    async def stop_bot(self) -> None:
        """Gracefully stop the Telegram bot."""
        if self._app is not None:
            await self._app.updater.stop()
            await self._app.stop()
            await self._app.shutdown()

    async def get_bot_username(self) -> str:
        """Return the bot's @username (requires bot to be started)."""
        me = await self._app.bot.get_me()
        return me.username or str(me.id)

    # -- Incoming messages ---------------------------------------------------

    async def _on_telegram_message(self, update, context) -> None:
        """Handle an incoming Telegram message."""
        logger.info("Received update: %s", update)
        message = update.effective_message
        chat = update.effective_chat
        user = update.effective_user
        if not message or not chat or not user:
            return

        if not self._is_allowed(chat.id, chat.type, user.id):
            logger.warning(
                "Dropping message from user %s in chat %s (not whitelisted)",
                user.id,
                chat.id,
            )
            return

        # -- Build content with any attachments ------------------------------
        parts: list[str] = []
        attachments = await self._download_attachments(message, context)
        for att in attachments:
            parts.append(f"[{att['filename']}]({att['path']})")

        text = message.text or message.caption or ""
        if text:
            parts.append(text)

        content = "\n".join(parts) if parts else ""
        if not content.strip():
            return

        # -- Determine session key -------------------------------------------
        if chat.type in ("group", "supergroup"):
            key = ("telegram", "group", str(chat.id))
        else:
            key = ("telegram", "dm", str(user.id))

        timestamp = datetime.now(tz=UTC).isoformat()
        author_name = user.full_name or user.username or str(user.id)

        reply_handle = {
            "chat_id": chat.id,
            "chat_type": chat.type,
        }

        if key not in self._active_sessions:
            # Mark as pending immediately to prevent duplicate create_session
            # requests if another message arrives before session_started.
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
                    "author": author_name,
                    "content": content,
                    "timestamp": timestamp,
                },
            }
        )

    # -- Attachment download -------------------------------------------------

    async def _download_attachments(self, message, context) -> list[dict]:
        """Download all attachments from a Telegram message."""
        attachments: list[dict] = []

        # Photos — take the highest-resolution variant.
        if message.photo:
            att = await self._download_file(message.photo[-1], context, "photo.jpg")
            if att:
                attachments.append(att)

        if message.document:
            fname = message.document.file_name or "document"
            att = await self._download_file(message.document, context, fname)
            if att:
                attachments.append(att)

        if message.voice:
            att = await self._download_file(message.voice, context, "voice.ogg")
            if att:
                attachments.append(att)

        if message.video:
            fname = message.video.file_name or "video.mp4"
            att = await self._download_file(message.video, context, fname)
            if att:
                attachments.append(att)

        if message.sticker:
            att = await self._download_file(message.sticker, context, "sticker.webp")
            if att:
                attachments.append(att)

        if message.audio:
            fname = message.audio.file_name or "audio.mp3"
            att = await self._download_file(message.audio, context, fname)
            if att:
                attachments.append(att)

        if message.video_note:
            att = await self._download_file(
                message.video_note, context, "video_note.mp4"
            )
            if att:
                attachments.append(att)

        return attachments

    async def _download_file(self, file_obj, context, filename: str) -> dict | None:
        """Download a single Telegram file to UPLOADS_DIR."""
        try:
            # Sanitize filename — Telegram file_name is user-controlled and
            # could contain path separators (e.g. "../../etc/cron.d/evil").
            filename = os.path.basename(filename)
            if not filename:
                filename = "attachment"

            size = getattr(file_obj, "file_size", None)
            if size and size > self.max_file_size:
                logger.warning("File %s too large (%d bytes), skipping", filename, size)
                return None

            tg_file = await context.bot.get_file(file_obj.file_id)

            unique_id = uuid.uuid4().hex[:12]
            dir_path = os.path.join(UPLOADS_DIR, unique_id)
            os.makedirs(dir_path, exist_ok=True)

            local_path = os.path.join(dir_path, filename)
            await tg_file.download_to_drive(local_path)

            logger.info("Downloaded %s to %s", filename, local_path)
            return {"filename": filename, "path": local_path}
        except Exception:
            logger.exception("Failed to download file %s", filename)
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
        """Send an agent reply back to Telegram, including any file attachments."""
        content = msg.get("content", "")
        key = tuple(msg.get("key", []))
        if not content:
            return

        if key not in self._active_sessions:
            logger.warning("Ignoring agent_message for unknown session: %s", key)
            return

        if len(key) < 3:
            logger.warning("Cannot determine chat_id from key: %s", key)
            return
        chat_id = int(key[2])

        # Extract local file references and send them as Telegram attachments.
        file_paths = _LOCAL_PATH_RE.findall(content)
        for file_path in file_paths:
            # Validate path stays under UPLOADS_DIR after normalization.
            safe = os.path.normpath(file_path)
            if not safe.startswith(UPLOADS_DIR + "/"):
                continue
            if not os.path.isfile(safe):
                continue
            try:
                # Strip markdown link syntax: [anything](/tmp/uploads/...)
                link_re = re.compile(r"\[[^\]]*\]\(" + re.escape(file_path) + r"\)")
                content = link_re.sub("", content)
                content = content.replace(file_path, "")
                await self._send_file(chat_id, safe)
            except Exception:
                logger.exception("Failed to send file %s", safe)

        # Send remaining text (if any) as a regular message.
        # Telegram has a 4096-character limit per message, so split if needed.
        content = content.strip()
        if content:
            try:
                for chunk in _split_message(content):
                    await self._app.bot.send_message(chat_id=chat_id, text=chunk)
            except Exception:
                logger.exception("Failed to send message to chat %s", chat_id)

    async def _send_file(self, chat_id: int, file_path: str) -> None:
        """Send a file to a Telegram chat, picking the appropriate API method."""
        ext = os.path.splitext(file_path)[1].lower()
        with open(file_path, "rb") as f:
            if ext in (".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp"):
                await self._app.bot.send_photo(chat_id=chat_id, photo=f)
            elif ext in (".mp4", ".avi", ".mov", ".mkv"):
                await self._app.bot.send_video(chat_id=chat_id, video=f)
            elif ext in (".mp3", ".wav", ".flac", ".m4a"):
                await self._app.bot.send_audio(chat_id=chat_id, audio=f)
            elif ext == ".ogg":
                await self._app.bot.send_voice(chat_id=chat_id, voice=f)
            else:
                await self._app.bot.send_document(chat_id=chat_id, document=f)
        logger.info("Sent file %s to chat %s", file_path, chat_id)

    # -- Request/response handlers -------------------------------------------

    async def handle_fetch_context(self, msg: dict) -> None:
        """Return empty context (Telegram Bot API has no message history)."""
        await self.bridge.send(
            {
                "type": "fetch_context_response",
                "req_id": msg["req_id"],
                "messages": [],
                "sync_token": "",
            }
        )

    async def handle_prompt_vars(self, msg: dict) -> None:
        """Return prompt variables describing the Telegram chat."""
        key = tuple(msg.get("key", []))

        if len(key) >= 2 and key[1] == "group":
            chat_type = "group chat"
        else:
            chat_type = "direct message"
        chat_id = key[2] if len(key) >= 3 else "unknown"

        prompt = (
            f"You are responding in a Telegram {chat_type}.\n"
            f"Chat ID: {chat_id}\n"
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
            "They will be automatically sent to the Telegram chat."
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
    """Connect to foreman, authenticate, run Telegram worker."""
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

        worker = TelegramWorker(bridge, settings)

        # Start the bot so we can discover our @username.
        await worker.start_bot()
        bot_username = await worker.get_bot_username()

        # -- Send ready ------------------------------------------------------
        bridge.send_sync(
            {
                "type": "ready",
                "self_identifier": f"telegram:@{bot_username}",
            }
        )
        logger.info("Sent ready as telegram:@%s", bot_username)

        # -- Run until shutdown or disconnect --------------------------------
        try:
            await worker.run_commands()
        finally:
            await worker.stop_bot()

    except Exception:
        logger.exception("Telegram worker error")
        raise
    finally:
        bridge.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    asyncio.run(_async_main())
