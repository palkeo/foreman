"""HTTP server and SSE broker for the web_server integration."""

from __future__ import annotations

import base64
import hmac
import json
import logging
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from foreman.proxy.proxy_utils import parse_content_length

from . import Message

if TYPE_CHECKING:
    from . import Integration

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

# Map of file extensions to MIME content types for static files.
CONTENT_TYPES = {
    ".html": "text/html",
    ".css": "text/css",
    ".js": "application/javascript",
    ".svg": "image/svg+xml",
}


class SSEBroker:
    """Fan-out broker for Server-Sent Events.

    Each conversation can have one SSE listener (single-user design).
    When send_reply() stores a message, it publishes to the queue here,
    and the SSE handler reads from the queue and writes to the client.
    """

    def __init__(self) -> None:
        self._queues: dict[int, queue.Queue] = {}
        self._lock = threading.Lock()

    def subscribe(self, conversation_id: int) -> queue.Queue:
        """Create a fresh queue for a conversation's SSE stream.

        Always replaces any existing queue — this handles page refreshes
        where the old handler thread hasn't detected the disconnect yet.
        The stale handler will stop receiving events and eventually die
        when it tries to write to the closed connection.
        """
        with self._lock:
            q = queue.Queue(maxsize=256)
            self._queues[conversation_id] = q
            return q

    def unsubscribe(self, conversation_id: int, q: queue.Queue) -> None:
        """Remove the queue only if it still belongs to this subscriber.

        After a page refresh, a new subscriber may have already replaced
        the queue.  The stale handler must not remove the new one.
        """
        with self._lock:
            if self._queues.get(conversation_id) is q:
                del self._queues[conversation_id]

    def publish(self, conversation_id: int, data: dict) -> None:
        """Push an event to the conversation's SSE queue (non-blocking)."""
        with self._lock:
            q = self._queues.get(conversation_id)
        if q is not None:
            try:
                q.put_nowait(data)
            except queue.Full:
                logger.warning(
                    "SSE queue full for conversation %d, dropping event",
                    conversation_id,
                )


class WebHandler(BaseHTTPRequestHandler):
    """HTTP request handler for the web chat interface."""

    protocol_version = "HTTP/1.1"
    integration: Integration

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug(format, *args)

    # -- Auth -----------------------------------------------------------------

    def _check_auth(self) -> bool:
        """Validate HTTP Basic Auth. Returns True if authorized."""
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Basic "):
            self._send_auth_challenge()
            return False
        try:
            decoded = base64.b64decode(auth[6:]).decode("utf-8")
            user, passwd = decoded.split(":", 1)
        except (ValueError, UnicodeDecodeError):
            self._send_auth_challenge()
            return False
        if not (
            hmac.compare_digest(user, self.integration.username)
            and hmac.compare_digest(passwd, self.integration.password)
        ):
            self._send_auth_challenge()
            return False
        return True

    def _send_auth_challenge(self) -> None:
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Foreman Web Server"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    # -- Routing --------------------------------------------------------------

    def do_GET(self) -> None:
        if not self._check_auth():
            return
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/" or path == "/index.html":
            self._serve_static("index.html", "text/html")
        elif path.startswith("/") and Path(path).suffix in CONTENT_TYPES:
            # Serve static assets (style.css, app.js, etc.)
            filename = path.lstrip("/")
            self._serve_static(filename, CONTENT_TYPES[Path(path).suffix])
        elif path == "/api/conversations":
            self._handle_list_conversations()
        elif self._match_conv_path(path, "/messages"):
            conv_id = self._extract_conversation_id(path, "/messages")
            if conv_id is not None:
                self._handle_list_messages(conv_id)
        elif self._match_conv_path(path, "/events"):
            conv_id = self._extract_conversation_id(path, "/events")
            if conv_id is not None:
                self._handle_sse(conv_id)
        else:
            self._error(404, "Not found")

    def do_POST(self) -> None:
        if not self._check_auth():
            return
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/api/conversations":
            self._handle_create_conversation()
        elif self._match_conv_path(path, "/messages"):
            conv_id = self._extract_conversation_id(path, "/messages")
            if conv_id is not None:
                self._handle_send_message(conv_id)
        else:
            self._error(404, "Not found")

    def do_DELETE(self) -> None:
        if not self._check_auth():
            return
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path.startswith("/api/conversations/"):
            conv_id = self._extract_conversation_id(path, "")
            if conv_id is not None:
                self._handle_end_session(conv_id)
        else:
            self._error(404, "Not found")

    # -- Helpers --------------------------------------------------------------

    @staticmethod
    def _match_conv_path(path: str, suffix: str) -> bool:
        """Check if path matches /api/conversations/{id}{suffix}."""
        prefix = "/api/conversations/"
        if not path.startswith(prefix):
            return False
        rest = path[len(prefix) :]
        if suffix:
            return rest.endswith(suffix)
        # For bare /api/conversations/{id}
        return "/" not in rest and rest.isdigit()

    def _extract_conversation_id(self, path: str, suffix: str) -> int | None:
        """Extract conversation id from URL path. Returns None on error."""
        prefix = "/api/conversations/"
        rest = path[len(prefix) :]
        rest = rest[: -len(suffix)].strip("/") if suffix else rest.strip("/")
        try:
            return int(rest)
        except ValueError:
            self._error(400, "Invalid conversation ID")
            return None

    def _read_body(self) -> bytes | None:
        content_length = (
            parse_content_length(self.headers.get("Content-Length"), "web") or 0
        )
        if content_length > 1_000_000:
            self._error(413, "Request body too large")
            return None
        return self.rfile.read(content_length) if content_length else b""

    def _json_response(self, status: int, body: Any) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _error(self, status: int, message: str) -> None:
        self._json_response(status, {"error": message})

    def _serve_static(self, filename: str, content_type: str) -> None:
        filepath = (STATIC_DIR / filename).resolve()
        if not filepath.is_relative_to(STATIC_DIR.resolve()) or not filepath.is_file():
            self._error(404, "File not found")
            return
        data = filepath.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # -- API handlers ---------------------------------------------------------

    def _handle_list_conversations(self) -> None:
        conversations = self.integration.db.list_conversations()
        self._json_response(200, conversations)

    def _handle_create_conversation(self) -> None:
        body = self._read_body()
        if body is None:
            return
        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            data = {}
        title = data.get("title", "New conversation")
        conversation = self.integration.db.create_conversation(title)
        self._json_response(201, conversation)

    def _handle_list_messages(self, conversation_id: int) -> None:
        messages = self.integration.db.get_messages(conversation_id)
        self._json_response(200, messages)

    def _handle_send_message(self, conversation_id: int) -> None:
        body = self._read_body()
        if body is None:
            return
        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            self._error(400, "Invalid JSON")
            return

        content = data.get("content", "").strip()
        if not content:
            self._error(400, "Empty message content")
            return

        # Check conversation exists
        conv = self.integration.db.get_conversation(conversation_id)
        if conv is None:
            self._error(404, "Conversation not found")
            return

        # Store user message in DB
        msg_row = self.integration.db.add_message(
            conversation_id=conversation_id,
            role="user",
            content=content,
        )

        # Get or create the session (spawns container on first message)
        session, created = self.integration.get_or_create_session(conversation_id)
        if session is None:
            self._error(500, "Failed to create session")
            return

        # Only forward via on_user_message if the session already existed.
        # For newly created sessions, on_session_start() will deliver all
        # pending messages from the DB to avoid duplicate delivery.
        if created:
            # Notify the frontend that a session has started.
            if self.integration.sse_broker is not None:
                self.integration.sse_broker.publish(
                    conversation_id, {"type": "session_started"}
                )
        else:
            msg = Message(
                author="user",
                content=content,
                timestamp=msg_row["created_at"],
            )
            session.on_user_message(msg)

        self._json_response(200, msg_row)

    def _handle_end_session(self, conversation_id: int) -> None:
        """End the active session for a conversation.

        This shuts down the running agent session but does NOT end the
        conversation itself.  The user can send another message at any
        time, which will spawn a fresh session with the full
        conversation history.
        """
        key = (str(conversation_id),)
        with self.integration.lock:
            info = self.integration.sessions.get(key)

        if info is not None:
            info.session.request_shutdown("user ended session")

        self._json_response(200, {"status": "ok"})

    def _handle_sse(self, conversation_id: int) -> None:
        """SSE endpoint: streams events for a conversation."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        broker = self.integration.sse_broker
        q = broker.subscribe(conversation_id)

        try:
            while True:
                try:
                    event = q.get(timeout=15)
                    data = json.dumps(event)
                    self.wfile.write(f"data: {data}\n\n".encode())
                    self.wfile.flush()
                except queue.Empty:
                    # Heartbeat to keep connection alive
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            logger.debug(
                "SSE client disconnected for conversation %d",
                conversation_id,
            )
        finally:
            broker.unsubscribe(conversation_id, q)


def start_web_server(integration: Integration) -> None:
    """Start the web server. Blocks forever (called from Integration.run())."""
    handler_class = type(
        "BoundWebHandler",
        (WebHandler,),
        {"integration": integration},
    )
    server = ThreadingHTTPServer((integration.host, integration.port), handler_class)
    logger.info("Web server listening on %s:%d", integration.host, integration.port)
    server.serve_forever()
