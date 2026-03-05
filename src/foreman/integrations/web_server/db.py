"""SQLite database for web_server conversations and messages."""

from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

_SCHEMA = """\
CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL DEFAULT 'New conversation',
    session_name TEXT DEFAULT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL
        REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_conversation
    ON messages(conversation_id, id);
"""


class WebDatabase:
    """Thread-safe SQLite database for conversations and messages.

    Uses a per-thread connection via threading.local() for safety,
    since sqlite3 connections are not thread-safe in Python.
    """

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        conn.executescript(_SCHEMA)
        conn.close()
        self._local = threading.local()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _get_conn(self) -> sqlite3.Connection:
        """Get or create a per-thread connection."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._connect()
            self._local.conn = conn
        return conn

    def create_conversation(self, title: str = "New conversation") -> dict:
        """Create a new conversation. Returns the conversation dict."""
        conn = self._get_conn()
        now = datetime.now(tz=UTC).isoformat()
        cursor = conn.execute(
            "INSERT INTO conversations (title, created_at) VALUES (?, ?)",
            (title, now),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM conversations WHERE id = ?",
            (cursor.lastrowid,),
        ).fetchone()
        return dict(row)

    def get_conversation(self, conversation_id: int) -> dict | None:
        """Get a single conversation by id."""
        conn = self._get_conn()
        row = conn.execute(
            "SELECT * FROM conversations WHERE id = ?",
            (conversation_id,),
        ).fetchone()
        return dict(row) if row else None

    def list_conversations(self) -> list[dict]:
        """List all conversations, newest first."""
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM conversations ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def update_conversation_session(
        self, conversation_id: int, session_name: str
    ) -> None:
        """Set the session_name for a conversation."""
        conn = self._get_conn()
        conn.execute(
            "UPDATE conversations SET session_name = ? WHERE id = ?",
            (session_name, conversation_id),
        )
        conn.commit()

    def delete_conversation(self, conversation_id: int) -> bool:
        """Delete a conversation and its messages. Returns True if found."""
        conn = self._get_conn()
        cursor = conn.execute(
            "DELETE FROM conversations WHERE id = ?",
            (conversation_id,),
        )
        conn.commit()
        return cursor.rowcount > 0

    def add_message(
        self,
        conversation_id: int,
        role: str,
        content: str,
    ) -> dict:
        """Add a message to a conversation. Returns the message dict."""
        conn = self._get_conn()
        now = datetime.now(tz=UTC).isoformat()
        cursor = conn.execute(
            "INSERT INTO messages (conversation_id, role, content, created_at) "
            "VALUES (?, ?, ?, ?)",
            (conversation_id, role, content, now),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM messages WHERE id = ?",
            (cursor.lastrowid,),
        ).fetchone()
        return dict(row)

    def get_messages(self, conversation_id: int) -> list[dict]:
        """Get all messages for a conversation, ordered by id."""
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM messages WHERE conversation_id = ? ORDER BY id",
            (conversation_id,),
        ).fetchall()
        return [dict(r) for r in rows]
