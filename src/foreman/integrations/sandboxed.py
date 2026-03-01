"""Sandboxed integration: runs a worker in a pre-existing Incus container/VM.

Starts an already-defined (stopped) Incus instance, waits for the worker
inside it to phone home over TCP, and proxies the Integration protocol
to the worker using JSON-lines over the TCP connection.

The worker in the container bridges some external system to foreman.
When messages arrive the worker sends ``create_session`` requests, and
foreman creates standard ephemeral session containers.  The sandboxed
integration proxies the Integration protocol to/from the worker.

If the worker disconnects (e.g. because the container restarted), the
integration kills all active sessions and waits for the worker to
reconnect.  The TCP listener and auth secret are kept across the
lifetime of the integration, so the restarted worker can phone home
with the same credentials.

Protocol::

    Auth:     worker → host: {"type": "auth", "secret": "..."}
              host → worker: {"type": "auth_ok"}
    Init:     host → worker: {"type": "init", "settings": {...}}
    Ready:    worker → host: {"type": "ready", "self_identifier": "..."}

    Session:  worker → host: {"type": "create_session", "key": [...], ...}
              worker → host: {"type": "user_message", "key": [...], ...}
              host → worker: {"type": "agent_message", "key": [...], ...}
              host → worker: {"type": "session_started", "key": [...]}
              host → worker: {"type": "session_ended", "key": [...]}

    Req/Resp: host → worker: {"type": "fetch_context", "req_id": "...", ...}
              worker → host: {"type": "fetch_context_response", ...}
              host → worker: {"type": "prompt_vars", "req_id": "...", ...}
              worker → host: {"type": "prompt_vars_response", ...}

    Control:  host → worker: {"type": "shutdown"}
              worker → host: {"type": "log", "level": "...", "message": "..."}
"""

from __future__ import annotations

import contextlib
import hmac
import json
import logging
import posixpath
import re
import secrets
import select
import socket
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any

from foreman import incus
from foreman.audit import SessionLog
from foreman.config import Config, ProfileConfig
from foreman.session import Message, Session, SessionManager, next_session_name

logger = logging.getLogger(__name__)

SANDBOX_SECRET_PATH = "/etc/foreman-sandbox"

# Directory convention for file attachments relayed between containers.
UPLOADS_DIR = "/tmp/foreman_uploads"

# Default maximum file size for relay (50 MB).
DEFAULT_MAX_FILE_SIZE = 50 * 1024 * 1024

# Default maximum total bytes of attachments per session (200 MB).
DEFAULT_MAX_SESSION_BYTES = 200 * 1024 * 1024

# Regex matching local paths under UPLOADS_DIR in message content.
_LOCAL_PATH_RE = re.compile(re.escape(UPLOADS_DIR) + r'/[^\s)"<>]+')


def _safe_upload_path(path: str) -> str | None:
    """Validate and normalize a path under UPLOADS_DIR.

    Returns the normalized path, or None if it escapes UPLOADS_DIR.
    """
    normalized = posixpath.normpath(path)
    if not normalized.startswith(UPLOADS_DIR + "/"):
        logger.warning("Rejecting path outside uploads dir: %s", path)
        return None
    return normalized


# ---------------------------------------------------------------------------
# TcpChannel: JSON-lines IPC over TCP
# ---------------------------------------------------------------------------


class TcpChannel:
    """Wraps a TCP socket for JSON-lines IPC with a container worker."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._rfile = sock.makefile("r", encoding="utf-8")
        self._wlock = threading.Lock()
        self._eof = False
        logger.debug("TcpChannel: created (peer=%s)", sock.getpeername())

    @property
    def is_closed(self) -> bool:
        """True once the remote end has closed the connection (or an error occurred)."""
        return self._eof

    def send(self, msg: dict) -> None:
        """Thread-safe JSON write."""
        logger.debug("TcpChannel: sending type=%s", msg.get("type", "?"))
        data = (json.dumps(msg) + "\n").encode("utf-8")
        with self._wlock:
            try:
                self._sock.sendall(data)
            except OSError:
                logger.debug("TcpChannel: send failed (socket closed)")

    def recv(self, timeout: float | None = None) -> dict | None:
        """Blocking read with optional timeout.  Returns None on timeout/EOF.

        After EOF or a socket error, ``is_closed`` becomes True.

        Uses ``select`` to implement the timeout instead of
        ``socket.settimeout`` because the buffered reader from
        ``makefile()`` enters an unrecoverable error state after a
        socket-level timeout (``cannot read from timed out object``).
        """
        if self._eof:
            return None
        # Use select() for timeout — never set a timeout on the socket
        # itself, as that poisons the makefile() buffered reader.
        readable, _, _ = select.select([self._sock], [], [], timeout)
        if not readable:
            return None
        try:
            line = self._rfile.readline()
            if not line:
                logger.debug("TcpChannel: EOF from remote end")
                self._eof = True
                return None
            msg = json.loads(line)
            logger.debug("TcpChannel: received type=%s", msg.get("type", "?"))
            return msg
        except json.JSONDecodeError as exc:
            logger.debug("TcpChannel: invalid JSON from remote: %s", exc)
            self._eof = True
            return None
        except OSError as exc:
            logger.debug("TcpChannel: recv error: %s", exc)
            self._eof = True
            return None

    def close(self) -> None:
        """Shutdown and close the socket."""
        logger.debug("TcpChannel: closing")
        self._eof = True
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        self._sock.close()


# ---------------------------------------------------------------------------
# PendingRequest: synchronous request/response helper
# ---------------------------------------------------------------------------


@dataclass
class PendingRequest:
    """A pending synchronous request waiting for a worker response."""

    event: threading.Event = field(default_factory=threading.Event)
    response: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Per-session state
# ---------------------------------------------------------------------------


@dataclass
class SessionState:
    """Tracks per-session state for the sandboxed integration."""

    session: Session
    relay_bytes: int = 0


# ---------------------------------------------------------------------------
# Message adaptor
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkerMessage:
    """Adapts a dict from the worker to the session.Message protocol."""

    author: str
    content: str
    timestamp: str

    def to_json(self) -> dict:
        return {
            "author": self.author,
            "content": self.content,
            "timestamp": self.timestamp,
        }

    def to_agent(self) -> str:
        return f"[{self.author}] {self.content}"

    @classmethod
    def from_dict(cls, d: dict) -> WorkerMessage:
        return cls(
            author=d.get("author", ""),
            content=d.get("content", ""),
            timestamp=d.get("timestamp", ""),
        )


# ---------------------------------------------------------------------------
# TCP accept + auth helpers
# ---------------------------------------------------------------------------


def _accept_and_auth(
    server_sock: socket.socket,
    expected_secret: str,
    timeout: float,
) -> socket.socket:
    """Accept one TCP connection and validate the auth handshake.

    Raises TimeoutError or RuntimeError on failure.
    """
    logger.debug("Waiting for worker connection (timeout=%.1fs)", timeout)
    server_sock.settimeout(timeout)
    try:
        conn, addr = server_sock.accept()
    except TimeoutError as exc:
        raise TimeoutError(f"Worker did not connect within {timeout}s") from exc
    logger.debug("Accepted connection from %s", addr)

    conn.settimeout(10.0)
    try:
        rfile = conn.makefile("r", encoding="utf-8")
        line = rfile.readline()
        if not line:
            conn.close()
            raise RuntimeError("Worker sent empty auth")
        msg = json.loads(line)
        if msg.get("type") != "auth" or not hmac.compare_digest(
            msg.get("secret", ""), expected_secret
        ):
            logger.debug("Auth rejected (type=%s)", msg.get("type"))
            _send_line(conn, {"type": "error", "message": "invalid auth"})
            conn.close()
            raise RuntimeError(f"Worker auth failed: type={msg.get('type')}")
    except (json.JSONDecodeError, OSError) as exc:
        conn.close()
        raise RuntimeError(f"Worker auth error: {exc}") from exc

    rfile.close()
    _send_line(conn, {"type": "auth_ok"})
    logger.debug("Auth OK from %s", addr)
    conn.settimeout(None)
    return conn


def _send_line(sock: socket.socket, msg: dict) -> None:
    """Send a single JSON line to a raw socket."""
    data = (json.dumps(msg) + "\n").encode("utf-8")
    sock.sendall(data)


# ---------------------------------------------------------------------------
# Integration
# ---------------------------------------------------------------------------


class Integration:
    """Sandboxed integration: worker in a pre-existing Incus container/VM.

    Subclasses are not expected — configure via settings in the config file.
    """

    INTEGRATION_NAME = "sandboxed"

    def __init__(
        self,
        *,
        config: Config,
        profile: ProfileConfig,
        session_manager: SessionManager,
        channel: TcpChannel,
        self_identifier: str,
        container_name: str,
        max_file_size: int,
        max_session_bytes: int,
        server_sock: socket.socket,
        auth_secret: str,
        worker_settings: dict,
    ) -> None:
        self.config = config
        self.profile = profile
        self.session_manager = session_manager
        self._channel = channel
        self.self_identifier = self_identifier
        self._container_name = container_name
        self._max_file_size = max_file_size
        self._max_session_bytes = max_session_bytes
        self._server_sock = server_sock
        self._auth_secret = auth_secret
        self._worker_settings = dict(worker_settings)
        self._states: dict[tuple[str, ...], SessionState] = {}
        self._lock = threading.Lock()
        self._pending: dict[str, PendingRequest] = {}
        self._pending_lock = threading.Lock()
        self._shutdown = threading.Event()

    @classmethod
    def from_entry(
        cls,
        config: Config,
        settings: dict[str, Any],
        profile: ProfileConfig,
        session_manager: SessionManager,
    ) -> Integration:
        """Start an existing Incus container, wait for phone-home, return instance."""
        worker_settings = dict(settings)
        container_name = worker_settings.pop("container", None)
        if not container_name:
            raise KeyError("Missing 'container' setting for sandboxed integration")

        # File relay limits — configurable per integration, passed to worker.
        max_file_size = int(worker_settings.pop("max_file_size", DEFAULT_MAX_FILE_SIZE))
        max_session_bytes = int(
            worker_settings.pop("max_session_bytes", DEFAULT_MAX_SESSION_BYTES)
        )
        # Optional explicit port (0 = OS-assigned random port).
        listen_port = int(worker_settings.pop("port", 0))
        if listen_port < 0 or listen_port > 65535:
            raise ValueError(f"port must be 0-65535, got {listen_port}")
        # Inject into worker settings so the worker enforces the same limits.
        worker_settings["max_file_size"] = max_file_size
        worker_settings["max_session_bytes"] = max_session_bytes

        logger.debug("Discovering bridge for container %s", container_name)
        bridge = incus.get_template_bridge(container_name)
        bridge_ip = incus.get_bridge_ip(bridge)
        logger.debug("Bridge %s has IP %s", bridge, bridge_ip)

        server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server_sock.bind((bridge_ip, listen_port))
        server_sock.listen(1)
        port = server_sock.getsockname()[1]

        auth_secret = secrets.token_urlsafe(32)

        logger.info(
            "Sandboxed: starting container %s, listening on %s:%d",
            container_name,
            bridge_ip,
            port,
        )

        incus.start_instance(container_name)
        logger.debug("Container %s started", container_name)

        try:
            logger.debug("Waiting for agent in %s", container_name)
            incus.wait_for_agent(container_name, config.incus.timeout)
            logger.debug("Waiting for network in %s", container_name)
            incus.wait_for_network(container_name, config.incus.timeout)

            # Push connection info AFTER start — VMs cannot receive
            # ``incus file push`` while stopped.  The worker inside the
            # container retries reading the file until it appears.
            secret_data = json.dumps(
                {"host": bridge_ip, "port": port, "secret": auth_secret}
            )
            logger.debug(
                "Pushing connection info to %s:%s",
                container_name,
                SANDBOX_SECRET_PATH,
            )
            incus.push_bytes(
                container_name,
                secret_data.encode(),
                SANDBOX_SECRET_PATH,
                mode="0644",
            )

            logger.debug("Waiting for worker to connect and authenticate")
            conn = _accept_and_auth(
                server_sock, auth_secret, timeout=config.incus.timeout
            )
        except Exception:
            logger.debug("Setup failed for %s, stopping container", container_name)
            server_sock.close()
            with contextlib.suppress(Exception):
                _stop_container(container_name)
            raise

        channel = TcpChannel(conn)

        logger.debug("Sending init to worker %s", container_name)
        channel.send({"type": "init", "settings": worker_settings})
        ready = channel.recv(timeout=30)
        if ready is None or ready.get("type") != "ready":
            logger.error("Worker %s did not send ready (got %r)", container_name, ready)
            channel.close()
            _stop_container(container_name)
            raise RuntimeError(f"Sandboxed worker did not send ready (got {ready!r})")

        logger.info(
            "Sandboxed: worker %s ready (identifier=%s)",
            container_name,
            ready.get("self_identifier", "sandboxed"),
        )

        return cls(
            config=config,
            profile=profile,
            session_manager=session_manager,
            channel=channel,
            self_identifier=ready.get("self_identifier", "sandboxed"),
            container_name=container_name,
            max_file_size=max_file_size,
            max_session_bytes=max_session_bytes,
            server_sock=server_sock,
            auth_secret=auth_secret,
            worker_settings=worker_settings,
        )

    # -- Main loop -----------------------------------------------------------

    def run(self) -> None:
        """Block forever reading from the worker channel.

        If the worker disconnects, all active sessions are killed and the
        integration attempts to reconnect.  The loop only exits on an
        explicit ``shutdown()`` call or when reconnection is no longer
        possible (container deleted, etc.).
        """
        logger.debug("Entering run loop for %s", self._container_name)
        try:
            while not self._shutdown.is_set():
                msg = self._channel.recv(timeout=1.0)
                if msg is None:
                    if self._channel.is_closed:
                        logger.error(
                            "[sandboxed] worker %s disconnected",
                            self._container_name,
                        )
                        self._on_worker_disconnect()
                        if not self._reconnect_worker():
                            break
                        logger.info(
                            "Worker %s reconnected, resuming run loop",
                            self._container_name,
                        )
                    continue

                msg_type = msg.get("type", "")
                match msg_type:
                    case "create_session":
                        self._handle_create_session(msg)
                    case "user_message":
                        self._handle_user_message(msg)
                    case t if t.endswith("_response"):
                        self._handle_response(msg)
                    case "log":
                        _LOG_LEVELS = {
                            "debug": logging.DEBUG,
                            "info": logging.INFO,
                            "warning": logging.WARNING,
                            "error": logging.ERROR,
                        }
                        level = _LOG_LEVELS.get(msg["level"].lower(), logging.INFO)
                        logger.log(
                            level,
                            "[sandboxed %s] %s",
                            self._container_name,
                            msg.get("message", ""),
                        )
                    case _:
                        logger.warning(
                            "[sandboxed] unknown message type from worker: %s",
                            msg_type,
                        )
        finally:
            # Ensure the container is stopped when the run loop exits,
            # whether from worker disconnect or shutdown request.
            if not self._shutdown.is_set():
                logger.debug(
                    "Run loop exited without shutdown, cleaning up %s",
                    self._container_name,
                )
                self.shutdown()
        logger.debug("Run loop ended for %s", self._container_name)

    def shutdown(self) -> None:
        """Request graceful shutdown."""
        logger.info("Shutting down sandboxed worker %s", self._container_name)
        self._shutdown.set()
        with contextlib.suppress(Exception):
            self._channel.send({"type": "shutdown"})
        self._channel.close()
        with contextlib.suppress(Exception):
            self._server_sock.close()
        with contextlib.suppress(Exception):
            _stop_container(self._container_name)

    # -- Reconnection --------------------------------------------------------

    def _on_worker_disconnect(self) -> None:
        """Clean up after a worker disconnect.

        Kills all active sessions, fails any in-flight synchronous
        requests, and closes the dead channel.
        """
        with self._lock:
            for state in list(self._states.values()):
                state.session.request_shutdown("worker disconnected")
            self._states.clear()
        with self._pending_lock:
            for pending in self._pending.values():
                pending.response = {"error": "worker disconnected"}
                pending.event.set()
            self._pending.clear()
        self._channel.close()

    def _reconnect_worker(self) -> bool:
        """Wait for the worker to reconnect after a disconnect.

        The TCP listener and auth secret are the same ones the worker
        was originally given, so a restarted worker can phone home
        without any intervention.  Blocks until a new connection
        arrives, shutdown is requested, or the container is deleted.
        """
        logger.info(
            "Waiting for worker %s to reconnect",
            self._container_name,
        )
        timeout = self.config.incus.timeout
        while not self._shutdown.is_set():
            try:
                conn = _accept_and_auth(
                    self._server_sock, self._auth_secret, timeout=timeout
                )
            except TimeoutError:
                if not incus.instance_exists(self._container_name):
                    logger.error(
                        "Container %s no longer exists, giving up",
                        self._container_name,
                    )
                    return False
                logger.debug(
                    "Still waiting for worker %s to reconnect",
                    self._container_name,
                )
                continue
            except Exception:
                logger.warning(
                    "Accept failed for %s, retrying",
                    self._container_name,
                    exc_info=True,
                )
                if self._shutdown.wait(5):
                    return False
                continue

            try:
                channel = TcpChannel(conn)
                channel.send({"type": "init", "settings": self._worker_settings})
                ready = channel.recv(timeout=30)
            except Exception:
                conn.close()
                logger.warning(
                    "Handshake failed for %s, retrying",
                    self._container_name,
                    exc_info=True,
                )
                continue

            if ready is None or ready.get("type") != "ready":
                logger.warning(
                    "Worker %s did not send ready after reconnect (got %r)",
                    self._container_name,
                    ready,
                )
                channel.close()
                continue

            # Safe to replace: all sessions were killed in
            # _on_worker_disconnect before entering this method.
            self._channel = channel
            self.self_identifier = ready.get("self_identifier", "sandboxed")
            logger.info(
                "Worker %s reconnected (identifier=%s)",
                self._container_name,
                self.self_identifier,
            )
            return True

        return False

    # -- Integration protocol methods ----------------------------------------

    def send_reply(self, session: Session, content: str) -> None:
        logger.debug("Sending agent_message to worker for session %s", session.key)
        # Relay files from the session container into the worker container
        # so the worker can send them to the external service.
        self._relay_files(
            session.container_name,
            self._container_name,
            content,
            session.key,
        )
        self._channel.send(
            {
                "type": "agent_message",
                "key": list(session.key),
                "content": content,
            }
        )

    def fetch_context(self, session: Session) -> tuple[list[Message], Any]:
        logger.debug("Requesting fetch_context for session %s", session.key)
        resp = self._send_request(
            "fetch_context",
            {
                "key": list(session.key),
                "reply_handle": session.reply_handle,
            },
        )
        messages = [WorkerMessage.from_dict(m) for m in resp.get("messages", [])]
        # Relay attachments from the worker container into the session
        # container.  This runs after the container is created (called from
        # run_session) so push_bytes is safe.  It also acts as a safety net
        # for files that _handle_user_message failed to relay because the
        # container did not exist yet when the message arrived.
        for msg in messages:
            self._relay_files(
                self._container_name, session.container_name, msg.content, session.key
            )
        logger.debug(
            "fetch_context returned %d messages for session %s",
            len(messages),
            session.key,
        )
        return messages, resp.get("sync_token", "")

    def agent_prompt_vars(self, session: Session) -> dict[str, str]:
        logger.debug("Requesting prompt_vars for session %s", session.key)
        resp = self._send_request(
            "prompt_vars",
            {
                "key": list(session.key),
                "reply_handle": session.reply_handle,
            },
        )
        return resp.get("vars", {})

    def session_start_metadata(self, session: Session) -> dict[str, object]:
        """Return empty metadata — no extra fields needed for sandboxed yet."""
        return {}

    def on_session_start(self, session: Session) -> None:
        logger.debug("Notifying worker: session_started %s", session.key)
        self._channel.send(
            {
                "type": "session_started",
                "key": list(session.key),
            }
        )

    def on_session_end(self, session: Session) -> None:
        logger.debug("Notifying worker: session_ended %s", session.key)
        self._channel.send(
            {
                "type": "session_ended",
                "key": list(session.key),
            }
        )
        with self._lock:
            self._states.pop(session.key, None)

    def on_agent_active(self, session: Session) -> None:
        pass

    def on_agent_idle(self, session: Session) -> None:
        pass

    # -- Internal helpers ----------------------------------------------------

    def _send_request(
        self, msg_type: str, payload: dict, timeout: float = 30.0
    ) -> dict:
        """Send a request and wait synchronously for the response."""
        req_id = uuid.uuid4().hex
        logger.debug(
            "Sending request %s (req_id=%s, timeout=%.1fs)",
            msg_type,
            req_id[:8],
            timeout,
        )
        pending = PendingRequest()
        with self._pending_lock:
            self._pending[req_id] = pending
        self._channel.send({"type": msg_type, "req_id": req_id, **payload})
        if not pending.event.wait(timeout):
            with self._pending_lock:
                self._pending.pop(req_id, None)
            logger.warning("Request %s timed out (req_id=%s)", msg_type, req_id[:8])
            raise TimeoutError(f"Worker did not respond to {msg_type}")
        with self._pending_lock:
            self._pending.pop(req_id, None)
        logger.debug("Request %s completed (req_id=%s)", msg_type, req_id[:8])
        return pending.response

    def _handle_response(self, msg: dict) -> None:
        """Route a *_response message to the pending request."""
        req_id = msg.get("req_id", "")
        logger.debug("Received %s (req_id=%s)", msg.get("type", "?"), req_id[:8])
        with self._pending_lock:
            pending = self._pending.get(req_id)
        if pending is None:
            logger.warning(
                "[sandboxed] received response for unknown req_id: %s",
                req_id,
            )
            return
        pending.response = msg
        pending.event.set()

    def _handle_create_session(self, msg: dict) -> None:
        """Worker requests a new session."""
        key = tuple(msg["key"])
        with self._lock:
            if key in self._states:
                logger.debug("Ignoring duplicate create_session for key %s", key)
                return
            session_name = next_session_name(self.profile.name, self.INTEGRATION_NAME)
            audit_log = SessionLog(session_name, self.config.log_root)
            session = Session(
                name=session_name,
                key=key,
                reply_handle=msg.get("reply_handle"),
                integration=self,
                profile=self.profile,
                audit_log=audit_log,
            )
            self._states[key] = SessionState(session=session)

        logger.info(
            "Creating session %s for key %s",
            session_name,
            key,
        )
        session.start(self.config, self.session_manager)

        # Block the worker run-loop until the session container is up.
        # After this returns, _handle_user_message can safely call
        # _relay_files (push_bytes will succeed).  The run-loop is
        # released BEFORE run_session calls fetch_context /
        # agent_prompt_vars (which use _send_request and need the
        # run-loop to dispatch *_response messages).
        logger.debug("Waiting for instance-ready on session %s", session_name)
        if not session._instance_ready.wait(timeout=60):
            logger.error(
                "Session %s instance-ready timed out, container may not exist",
                session_name,
            )

    def _relay_files(
        self,
        source_container: str,
        dest_container: str,
        content: str,
        session_key: tuple[str, ...],
    ) -> None:
        """Transfer files referenced in *content* between containers.

        Scans for paths under ``UPLOADS_DIR``, pulls each file from the
        source container, and pushes it into the destination container at
        the same path.
        """
        paths = _LOCAL_PATH_RE.findall(content)
        if not paths:
            return

        seen: set[str] = set()
        for path in paths:
            path = _safe_upload_path(path)
            if path is None or path in seen:
                continue
            seen.add(path)

            try:
                data = incus.pull_bytes(
                    source_container, path, max_size=self._max_file_size
                )
            except (incus.IncusError, ValueError):
                logger.warning(
                    "Failed to pull %s from %s",
                    path,
                    source_container,
                    exc_info=True,
                )
                continue

            if not self._track_session_bytes(session_key, len(data)):
                continue

            try:
                incus.push_bytes(dest_container, data, path, mode="0644")
                logger.debug(
                    "Relayed %s (%d bytes) %s -> %s",
                    path,
                    len(data),
                    source_container,
                    dest_container,
                )
            except Exception:
                logger.warning(
                    "Failed to push %s to %s",
                    path,
                    dest_container,
                    exc_info=True,
                )

    def _track_session_bytes(self, session_key: tuple[str, ...], nbytes: int) -> bool:
        """Track cumulative relay bytes per session.  Returns False if over limit."""
        with self._lock:
            state = self._states.get(session_key)
            if state is None:
                return False
            if state.relay_bytes + nbytes > self._max_session_bytes:
                logger.warning(
                    "Session %s attachment limit reached (%d + %d > %d)",
                    session_key,
                    state.relay_bytes,
                    nbytes,
                    self._max_session_bytes,
                )
                return False
            state.relay_bytes += nbytes
        return True

    def _handle_user_message(self, msg: dict) -> None:
        """Worker forwards a user message to an existing session."""
        key = tuple(msg["key"])
        with self._lock:
            state = self._states.get(key)
        if state is None:
            logger.warning(
                "[sandboxed] user_message for unknown session key %s",
                key,
            )
            return
        session = state.session
        raw = msg.get("message", {})
        content = raw.get("content", "")
        logger.debug(
            "Forwarding user_message to session %s (author=%s)",
            key,
            raw.get("author", "?"),
        )

        # Relay files from the worker container into the session container
        # so the agent can access them.
        self._relay_files(self._container_name, session.container_name, content, key)

        worker_msg = WorkerMessage(
            author=raw.get("author", ""),
            content=content,
            timestamp=raw.get("timestamp", ""),
        )
        session.on_user_message(worker_msg)


def _stop_container(name: str) -> None:
    """Stop a container without deleting it (it's persistent, not ephemeral)."""
    logger.info("Stopping container %s", name)
    incus.stop_instance(name)
