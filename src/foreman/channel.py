"""TCP channel server: bidirectional JSON-lines between foreman and containers.

Each container runs a phone-home service that connects back to the
ChannelServer, authenticates with its session secret, and then exchanges
newline-delimited JSON messages over the TCP connection.
"""

from __future__ import annotations

import contextlib
import json
import logging
import pathlib
import socket
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from foreman.session import SessionManager

logger = logging.getLogger(__name__)

TIMEOUT_WARNING_PROMPT = (
    pathlib.Path(__file__).parent.joinpath("prompts", "timeout_warning.txt").read_text()
)


class SessionChannel:
    """One TCP connection from a container.

    Provides thread-safe send over a JSON-lines TCP socket.
    Incoming messages are dispatched via *on_message* callback;
    *on_close* is called when the connection ends.
    """

    def __init__(
        self,
        sock: socket.socket,
        secret: str,
        on_message: Callable[[dict], None],
        on_close: Callable[[], None],
    ) -> None:
        self._sock = sock
        self._wfile = sock.makefile("wb")
        self._lock = threading.Lock()
        self.secret = secret
        self.done = threading.Event()
        self._on_message = on_message
        self._on_close = on_close

        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        """Background thread: read JSON lines from socket, dispatch."""
        try:
            with self._sock.makefile("rb") as rfile:
                for line in rfile:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        logger.warning(
                            "Channel: invalid JSON from container: %r", line[:200]
                        )
                        continue
                    self._on_message(msg)
            logger.debug("Channel: read loop ended normally")
        except (OSError, ConnectionError):
            logger.debug("Channel: read loop ended (connection closed)")
        except Exception:
            logger.error(
                "Channel: read loop ended with unexpected error", exc_info=True
            )
        finally:
            self.done.set()
            self._on_close()

    def send(self, msg: dict) -> None:
        """JSON-serialize + newline, write to socket. Thread-safe."""
        data = json.dumps(msg, separators=(",", ":")).encode() + b"\n"
        with self._lock:
            try:
                self._wfile.write(data)
                self._wfile.flush()
            except OSError:
                logger.debug("Channel: send failed (connection closed)")
                self.done.set()

    # -- Convenience senders --

    def send_config(
        self,
        system_prompt: str,
        env: dict[str, str],
    ) -> None:
        self.send(
            {
                "type": "config",
                "system_prompt": system_prompt,
                "env": env,
            }
        )

    def send_message(self, message: str) -> None:
        self.send({"type": "message", "content": message})

    def send_timeout_warning(self, remaining: int) -> None:
        self.send(
            {
                "type": "message",
                "content": TIMEOUT_WARNING_PROMPT.format(remaining=remaining),
            }
        )

    def close(self) -> None:
        logger.debug("Closing channel.")
        self.done.set()
        with contextlib.suppress(OSError):
            self._wfile.close()
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        self._sock.close()


class ChannelServer:
    """Accepts TCP connections from containers, matches to sessions.

    Binds to 0.0.0.0:{port}, listens in a daemon thread. On accept,
    reads the auth message, looks up the session, and creates a
    SessionChannel.
    """

    def __init__(self, session_manager: SessionManager, port: int = 0) -> None:
        self._session_manager = session_manager
        self._server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server_sock.bind(("0.0.0.0", port))
        self._server_sock.listen(16)
        self.port = self._server_sock.getsockname()[1]

        self._channels: dict[str, SessionChannel] = {}
        self._channel_events: dict[str, threading.Event] = {}
        # Callbacks to wire into SessionChannel, keyed by secret.
        self._channel_callbacks: dict[
            str, tuple[Callable[[dict], None], Callable[[], None]]
        ] = {}
        self._lock = threading.Lock()
        self._running = False

    def start(self) -> None:
        """Start the accept loop in a daemon thread."""
        self._running = True
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()
        logger.info("Channel server listening on 0.0.0.0:%d", self.port)

    def _accept_loop(self) -> None:
        """Accept connections, authenticate, create channels."""
        self._server_sock.settimeout(1.0)
        while self._running:
            try:
                conn, addr = self._server_sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            logger.debug("Channel: connection from %s", addr)
            threading.Thread(
                target=self._handle_connection,
                args=(conn, addr),
                daemon=True,
            ).start()

    def _handle_connection(self, conn: socket.socket, addr: Any) -> None:
        """Read auth message, validate, create SessionChannel."""
        conn.settimeout(10.0)
        try:
            rfile = conn.makefile("rb")
            line = rfile.readline()
            if not line:
                logger.warning("Channel: empty auth from %s", addr)
                conn.close()
                return
            msg = json.loads(line.strip())
            if msg.get("type") != "auth":
                logger.warning(
                    "Channel: expected auth, got %s from %s", msg.get("type"), addr
                )
                conn.close()
                return
            secret = msg.get("secret", "")
            session = self._session_manager.get_session(secret)
            if session is None:
                logger.warning("Channel: invalid secret from %s", addr)
                _send_line(conn, {"type": "error", "message": "invalid secret"})
                conn.close()
                return
        except Exception:
            logger.warning("Channel: auth failed from %s", addr, exc_info=True)
            conn.close()
            return

        conn.settimeout(None)
        _send_line(conn, {"type": "auth_ok"})

        with self._lock:
            callbacks = self._channel_callbacks.pop(secret, None)

        if callbacks is None:
            # register_callbacks hasn't been called yet for this secret.
            logger.warning("Channel: no callbacks registered for %s, closing", addr)
            conn.close()
            return

        channel = SessionChannel(conn, secret, callbacks[0], callbacks[1])
        logger.info("Channel: authenticated session %s from %s", session.name, addr)

        with self._lock:
            self._channels[secret] = channel
            event = self._channel_events.get(secret)
            if event:
                event.set()

    def register_callbacks(
        self,
        secret: str,
        on_message: Callable[[dict], None],
        on_close: Callable[[], None],
    ) -> None:
        """Register callbacks for a future channel connection (non-blocking).

        Must be called before the container connects.  The callbacks are
        wired into the ``SessionChannel`` when ``_handle_connection``
        accepts an authenticated connection for *secret*.
        """
        with self._lock:
            self._channel_callbacks[secret] = (on_message, on_close)
            self._channel_events.setdefault(secret, threading.Event())

    def wait_for_connection(
        self,
        secret: str,
        timeout: float,
    ) -> SessionChannel:
        """Block until a channel for this secret is available.

        :meth:`register_callbacks` must have been called first.

        Raises TimeoutError if no channel connects in time.
        """
        with self._lock:
            channel = self._channels.get(secret)
            if channel:
                return channel
            event = self._channel_events.get(secret)

        if event is None:
            raise RuntimeError(
                "register_callbacks() must be called before wait_for_connection()"
            )

        if not event.wait(timeout):
            with self._lock:
                self._channel_callbacks.pop(secret, None)
            raise TimeoutError(
                f"Container did not connect to channel server within {timeout}s"
            )

        with self._lock:
            channel = self._channels.get(secret)
            self._channel_events.pop(secret, None)
        if channel is None:
            raise TimeoutError("Channel was not created despite event being set")
        return channel

    def remove_channel(self, secret: str) -> None:
        """Remove a channel from the server (called during cleanup)."""
        with self._lock:
            channel = self._channels.pop(secret, None)
            self._channel_events.pop(secret, None)
        if channel:
            channel.close()

    def shutdown(self) -> None:
        """Stop accept loop, close all channels."""
        self._running = False
        with contextlib.suppress(OSError):
            self._server_sock.close()
        with self._lock:
            for channel in self._channels.values():
                channel.close()
            self._channels.clear()
            # Wake any waiters
            for event in self._channel_events.values():
                event.set()
            self._channel_events.clear()


def _send_line(sock: socket.socket, msg: dict) -> None:
    """Send a single JSON line to a raw socket."""
    data = json.dumps(msg, separators=(",", ":")).encode() + b"\n"
    sock.sendall(data)
