"""Web server integration: chat UI with SSE for real-time messaging.

Design: conversations are permanent — they are never "ended" or closed.
Each conversation can have at most one active *session* (agent container)
at a time.  When a session ends (timeout, error, explicit user action),
the conversation stays open: the user can send another message at any
time, which spawns a fresh session that receives the full conversation
history from the database.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any

from foreman import session as session_module
from foreman.audit import SessionLog
from foreman.config import Config, ProfileConfig
from foreman.session import Session, SessionManager, next_session_name

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Message:
    """A chat message satisfying the session.Message protocol."""

    author: str
    content: str
    timestamp: str

    def to_json(self) -> dict:
        return {
            "author": self.author,
            "timestamp": self.timestamp,
            "content": self.content,
        }

    def to_agent(self) -> str:
        return f"[{self.author}] {self.content}"


@dataclass
class WebSessionInfo:
    """Per-conversation state tracked by the integration."""

    session: Session
    conversation_id: int


# Imported after Message/WebSessionInfo are defined because server.py
# imports Message from this module (circular import otherwise).
from .db import WebDatabase  # noqa: E402
from .server import SSEBroker, start_web_server  # noqa: E402


class Integration:
    """Web server integration exposing a chat UI with SSE."""

    INTEGRATION_NAME = "web"
    REQUIRED_SETTINGS = ("port", "username", "password")

    def __init__(
        self,
        config: Config,
        profile: ProfileConfig,
        session_manager: SessionManager,
        port: int,
        username: str,
        password: str,
        host: str = "127.0.0.1",
    ) -> None:
        self.config = config
        self.profile = profile
        self.session_manager = session_manager
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.self_identifier = f"web_server:{host}:{port}"
        self.sessions: dict[tuple[str, ...], WebSessionInfo] = {}
        self.lock = threading.Lock()
        # Lazy-initialized in run()
        self.db = None
        self.sse_broker = None

    def __repr__(self) -> str:
        return f"Integration(web_server, host={self.host}, port={self.port})"

    @classmethod
    def from_entry(
        cls,
        config: Config,
        settings: dict[str, Any],
        profile: ProfileConfig,
        session_manager: SessionManager,
    ) -> Integration:
        """Create from integration config entry."""
        for fld in cls.REQUIRED_SETTINGS:
            if fld not in settings:
                raise KeyError(
                    f"Missing required field '{fld}' for web_server integration"
                )
        port = settings["port"]
        if not isinstance(port, int) or not (1 <= port <= 65535):
            raise ValueError(f"'port' must be an integer 1-65535, got {port!r}")
        host = settings.get("host", "127.0.0.1")
        return cls(
            config=config,
            profile=profile,
            session_manager=session_manager,
            port=port,
            username=settings["username"],
            password=settings["password"],
            host=host,
        )

    def run(self) -> None:
        """Start the HTTP server. Blocks forever."""
        db_path = self.config.data_root / "web_server.db"
        self.db = WebDatabase(db_path)
        self.sse_broker = SSEBroker()

        logger.info("Starting web_server integration on port %d", self.port)
        start_web_server(self)

    def get_or_create_session(
        self, conversation_id: int
    ) -> tuple[Session | None, bool]:
        """Get existing session or create a new one for the conversation.

        Returns (session, created) where created is True if a new session
        was just spawned. Returns (None, False) if the conversation doesn't exist.
        """
        key = (str(conversation_id),)

        with self.lock:
            info = self.sessions.get(key)
            if info is not None:
                return info.session, False

            conversation = self.db.get_conversation(conversation_id)
            if conversation is None:
                return None, False

            session_name = next_session_name(self.profile.name, self.INTEGRATION_NAME)
            audit_log = SessionLog(session_name, self.config.log_root)

            reply_handle = {
                "conversation_id": conversation_id,
                "title": conversation["title"],
            }
            session = Session(
                name=session_name,
                key=key,
                reply_handle=reply_handle,
                integration=self,
                profile=self.profile,
                audit_log=audit_log,
            )
            self.sessions[key] = WebSessionInfo(
                session=session,
                conversation_id=conversation_id,
            )

        self.db.update_conversation_session(conversation_id, session_name)

        thread = threading.Thread(
            target=session_module.run_session,
            args=(session, self.config, self.session_manager),
            daemon=True,
        )
        thread.start()

        return session, True

    # -- Integration protocol methods -----------------------------------------

    def send_reply(self, session: Session, content: str) -> None:
        """Store the agent reply in DB and push to SSE."""
        conversation_id = session.reply_handle["conversation_id"]
        msg_row = self.db.add_message(
            conversation_id=conversation_id,
            role="assistant",
            content=content,
        )
        if self.sse_broker is not None:
            self.sse_broker.publish(
                conversation_id, {"type": "message", "message": msg_row}
            )

    def fetch_context(self, session: Session) -> tuple[list[Message], str]:
        """Return conversation messages as context for the agent."""
        conversation_id = session.reply_handle["conversation_id"]
        rows = self.db.get_messages(conversation_id)
        messages = [
            Message(
                author=row["role"],
                content=row["content"],
                timestamp=row["created_at"],
            )
            for row in rows
        ]
        token = str(rows[-1]["id"]) if rows else "0"
        return messages, token

    def agent_prompt_vars(self, session: Session) -> dict[str, str]:
        """Return template variables for the agent prompt."""
        title = session.reply_handle.get("title", "Untitled")
        prompt = (
            f"You are chatting with a user via a web interface.\n"
            f"Conversation title: {title}\n"
            "This is a direct one-on-one conversation. Every message is "
            "directed at you and requires your response."
        )
        return {"integration_prompt": prompt}

    def session_start_metadata(self, session: Session) -> dict[str, object]:
        """Return empty metadata — no extra fields needed for web yet."""
        return {}

    def on_session_start(self, session: Session) -> None:
        """Deliver the trigger message to the agent.

        Only the last user message is delivered here — it's the one
        that caused this session to start.  The full conversation
        history is already available to the agent via /etc/context.json
        (written by fetch_context()).
        """
        conversation_id = session.reply_handle["conversation_id"]
        rows = self.db.get_messages(conversation_id)
        for row in reversed(rows):
            if row["role"] == "user":
                msg = Message(
                    author="user",
                    content=row["content"],
                    timestamp=row["created_at"],
                )
                session.on_user_message(msg)
                break

    def on_session_end(self, session: Session) -> None:
        """Clean up session state when the agent container stops.

        The conversation stays open — sending another message will spawn
        a new session with the full conversation history from the DB.
        """
        conversation_id = session.reply_handle["conversation_id"]

        with self.lock:
            self.sessions.pop(session.key, None)

        # Clear session_name so the UI shows "no active session" on refresh.
        self.db.update_conversation_session(conversation_id, None)

        if self.sse_broker is not None:
            self.sse_broker.publish(conversation_id, {"type": "session_ended"})

    def on_agent_active(self, session: Session) -> None:
        pass

    def on_agent_idle(self, session: Session) -> None:
        pass
