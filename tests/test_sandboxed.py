"""Tests for the sandboxed integration (Incus container worker over TCP)."""

from __future__ import annotations

import json
import socket
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from foreman.config import Config, IncusConfig, ProfileConfig, ServerConfig
from foreman.integrations.sandboxed import (
    Integration,
    PendingRequest,
    SessionState,
    TcpChannel,
    WorkerMessage,
    _accept_and_auth,
    _send_line,
)
from foreman.session import SessionManager

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_config(tmp_path) -> Config:
    return Config(
        profiles={"test": ProfileConfig(template="test-template", max_runtime=30)},
        integrations=[],
        incus=IncusConfig(timeout=10),
        server=ServerConfig(port=9999),
        data_root=tmp_path,
    )


def _make_socketpair():
    """Create a TCP socketpair via a loopback connection."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client.connect(("127.0.0.1", port))
    conn, _ = server.accept()
    server.close()
    return conn, client


def _send_json(sock: socket.socket, msg: dict) -> None:
    sock.sendall((json.dumps(msg) + "\n").encode())


def _recv_json(sock: socket.socket, timeout: float = 5.0) -> dict | None:
    sock.settimeout(timeout)
    rfile = sock.makefile("r", encoding="utf-8")
    line = rfile.readline()
    if not line:
        return None
    return json.loads(line)


class FakeWorker:
    """Simulates a worker in a container connecting over TCP.

    Runs an echo-like protocol handler in a background thread.
    """

    def __init__(self, host: str, port: int, secret: str) -> None:
        self.host = host
        self.port = port
        self.secret = secret
        self._sock: socket.socket | None = None
        self._rfile = None
        self._thread: threading.Thread | None = None
        self._running = False

    def connect_and_auth(self) -> None:
        """Connect to the integration's TCP server and authenticate."""
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.connect((self.host, self.port))
        _send_line(self._sock, {"type": "auth", "secret": self.secret})
        self._rfile = self._sock.makefile("r", encoding="utf-8")
        # Read auth_ok
        line = self._rfile.readline()
        auth_resp = json.loads(line)
        assert auth_resp["type"] == "auth_ok"

    def do_init_ready(self, identifier: str = "test-worker") -> dict:
        """Read init message and send ready response.  Returns init msg."""
        assert self._rfile is not None
        line = self._rfile.readline()
        init_msg = json.loads(line)
        assert init_msg["type"] == "init"
        _send_line(self._sock, {"type": "ready", "self_identifier": identifier})
        return init_msg

    def start_echo_loop(
        self, *, context_messages: list[dict[str, str]] | None = None
    ) -> None:
        """Start a background thread that echoes protocol requests.

        *context_messages*, when provided, is returned by ``fetch_context``
        instead of an empty list.
        """
        self._running = True
        ctx_msgs = context_messages or []

        def _loop():
            assert self._rfile is not None
            while self._running:
                try:
                    self._sock.settimeout(0.5)
                    line = self._rfile.readline()
                    if not line:
                        break
                    msg = json.loads(line)
                except (TimeoutError, json.JSONDecodeError, OSError):
                    continue

                msg_type = msg.get("type", "")
                if msg_type == "fetch_context":
                    _send_line(
                        self._sock,
                        {
                            "type": "fetch_context_response",
                            "req_id": msg["req_id"],
                            "messages": ctx_msgs,
                            "sync_token": "",
                        },
                    )
                elif msg_type == "prompt_vars":
                    _send_line(
                        self._sock,
                        {
                            "type": "prompt_vars_response",
                            "req_id": msg["req_id"],
                            "vars": {"integration_prompt": "echo"},
                        },
                    )
                elif msg_type == "shutdown":
                    break
                # agent_message, session_started, session_ended are silently consumed.

        self._thread = threading.Thread(target=_loop, daemon=True)
        self._thread.start()

    def recv(self, timeout: float = 5.0) -> dict | None:
        """Read one message from the integration."""
        assert self._rfile is not None
        self._sock.settimeout(timeout)
        try:
            line = self._rfile.readline()
            if not line:
                return None
            return json.loads(line)
        except (TimeoutError, json.JSONDecodeError, OSError):
            return None

    def send(self, msg: dict) -> None:
        _send_line(self._sock, msg)

    def close(self) -> None:
        self._running = False
        if self._sock:
            self._sock.close()
        if self._thread:
            self._thread.join(timeout=2)


def _make_integration_with_worker(
    tmp_path,
    *,
    start_run_loop: bool = True,
    context_messages: list[dict[str, str]] | None = None,
) -> tuple[Integration, FakeWorker]:
    """Create an Integration connected to a FakeWorker via TCP.

    Bypasses incus calls entirely — the FakeWorker connects directly.
    The server socket is kept open (as in production) so that
    reconnection tests can reuse it.
    """
    config = _make_config(tmp_path)
    profile = config.profiles["test"]
    session_manager = SessionManager()

    # Set up TCP server
    server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server_sock.bind(("127.0.0.1", 0))
    server_sock.listen(1)
    port = server_sock.getsockname()[1]
    auth_secret = "test-secret-123"

    # Connect fake worker
    worker = FakeWorker("127.0.0.1", port, auth_secret)

    def _connect():
        worker.connect_and_auth()
        worker.do_init_ready("test-worker")

    t = threading.Thread(target=_connect, daemon=True)
    t.start()

    # Accept and auth on integration side
    conn = _accept_and_auth(server_sock, auth_secret, timeout=5)

    channel = TcpChannel(conn)
    channel.send({"type": "init", "settings": {}})
    ready = channel.recv(timeout=5)
    assert ready is not None and ready["type"] == "ready"

    t.join(timeout=5)

    integration = Integration(
        config=config,
        profile=profile,
        session_manager=session_manager,
        channel=channel,
        self_identifier=ready.get("self_identifier", "sandboxed"),
        container_name="test-container",
        max_file_size=50 * 1024 * 1024,
        max_session_bytes=200 * 1024 * 1024,
        server_sock=server_sock,
        auth_secret=auth_secret,
        worker_settings={},
    )

    if start_run_loop:
        worker.start_echo_loop(context_messages=context_messages)
        threading.Thread(target=integration.run, daemon=True).start()

    return integration, worker


# ---------------------------------------------------------------------------
# Tests: TcpChannel
# ---------------------------------------------------------------------------


class TestTcpChannel:
    def test_send_recv_roundtrip(self):
        """Channel can send and receive JSON messages."""
        host_sock, worker_sock = _make_socketpair()

        received = []

        def _echo():
            rfile = worker_sock.makefile("r", encoding="utf-8")
            line = rfile.readline()
            msg = json.loads(line)
            received.append(msg)
            worker_sock.sendall((json.dumps({"echo": msg}) + "\n").encode())
            rfile.close()

        t = threading.Thread(target=_echo, daemon=True)
        t.start()

        channel = TcpChannel(host_sock)
        channel.send({"hello": "world"})
        resp = channel.recv(timeout=5)

        assert received == [{"hello": "world"}]
        assert resp == {"echo": {"hello": "world"}}

        worker_sock.close()
        channel.close()
        t.join(timeout=2)

    def test_recv_timeout(self):
        """recv returns None on timeout."""
        host_sock, worker_sock = _make_socketpair()
        channel = TcpChannel(host_sock)

        result = channel.recv(timeout=0.1)
        assert result is None
        assert not channel.is_closed  # timeout does NOT mark as closed

        worker_sock.close()
        channel.close()

    def test_is_closed_on_eof(self):
        """is_closed becomes True when the remote end closes."""
        host_sock, worker_sock = _make_socketpair()
        channel = TcpChannel(host_sock)
        assert not channel.is_closed

        worker_sock.close()
        result = channel.recv(timeout=1.0)
        assert result is None
        assert channel.is_closed

        channel.close()


# ---------------------------------------------------------------------------
# Tests: _accept_and_auth
# ---------------------------------------------------------------------------


class TestAcceptAndAuth:
    def test_valid_auth(self):
        """Successful auth returns a connected socket."""
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        secret = "test-secret"

        def _client():
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.connect(("127.0.0.1", port))
            _send_line(s, {"type": "auth", "secret": secret})
            rfile = s.makefile("r", encoding="utf-8")
            resp = json.loads(rfile.readline())
            assert resp["type"] == "auth_ok"
            s.close()

        t = threading.Thread(target=_client, daemon=True)
        t.start()

        conn = _accept_and_auth(server, secret, timeout=5)
        assert conn is not None
        conn.close()
        server.close()
        t.join(timeout=2)

    def test_invalid_secret(self):
        """Auth fails with wrong secret."""
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]

        def _client():
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.connect(("127.0.0.1", port))
            _send_line(s, {"type": "auth", "secret": "wrong"})
            # Read error response
            rfile = s.makefile("r", encoding="utf-8")
            rfile.readline()
            s.close()

        t = threading.Thread(target=_client, daemon=True)
        t.start()

        with pytest.raises(RuntimeError, match="auth failed"):
            _accept_and_auth(server, "correct-secret", timeout=5)

        server.close()
        t.join(timeout=2)

    def test_timeout(self):
        """Auth raises TimeoutError if nobody connects."""
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(1)

        with pytest.raises(TimeoutError, match="did not connect"):
            _accept_and_auth(server, "secret", timeout=0.1)

        server.close()


# ---------------------------------------------------------------------------
# Tests: WorkerMessage.from_dict
# ---------------------------------------------------------------------------


class TestWorkerMessageFromDict:
    def test_converts_dict(self):
        msg = WorkerMessage.from_dict(
            {
                "author": "alice",
                "content": "hello",
                "timestamp": "2025-01-01",
            }
        )
        assert msg.author == "alice"
        assert msg.content == "hello"
        assert msg.to_agent() == "[alice] hello"

    def test_missing_fields_default_empty(self):
        msg = WorkerMessage.from_dict({})
        assert msg.author == ""
        assert msg.content == ""


# ---------------------------------------------------------------------------
# Tests: Integration with FakeWorker
# ---------------------------------------------------------------------------


class TestIntegration:
    def test_connected_integration(self, tmp_path):
        """from_entry-style setup works end to end."""
        integration, worker = _make_integration_with_worker(tmp_path)
        assert integration.self_identifier == "test-worker"
        integration.shutdown()
        worker.close()

    def test_fetch_context_roundtrip(self, tmp_path):
        """fetch_context request/response works."""
        integration, worker = _make_integration_with_worker(tmp_path)
        try:
            session = MagicMock()
            session.key = ("test", "ctx")
            session.reply_handle = {"some": "handle"}
            messages, sync_token = integration.fetch_context(session)
            assert messages == []
            assert sync_token == ""
        finally:
            integration.shutdown()
            worker.close()

    def test_fetch_context_relays_files(self, tmp_path):
        """fetch_context relays attachments from context messages."""
        context_messages = [
            {
                "author": "alice",
                "content": "see [voice.ogg](/tmp/foreman_uploads/1/ab/voice.ogg)",
                "timestamp": "2026-02-28T10:00:00Z",
            },
        ]
        integration, worker = _make_integration_with_worker(
            tmp_path, context_messages=context_messages
        )
        try:
            session = MagicMock()
            session.key = ("test", "relay")
            session.container_name = "session-container"
            session.reply_handle = {}
            with patch.object(integration, "_relay_files") as mock_relay:
                messages, _ = integration.fetch_context(session)
                assert len(messages) == 1
                mock_relay.assert_called_once_with(
                    "test-container",
                    "session-container",
                    "see [voice.ogg](/tmp/foreman_uploads/1/ab/voice.ogg)",
                    ("test", "relay"),
                )
        finally:
            integration.shutdown()
            worker.close()

    def test_agent_prompt_vars_roundtrip(self, tmp_path):
        """agent_prompt_vars request/response works."""
        integration, worker = _make_integration_with_worker(tmp_path)
        try:
            session = MagicMock()
            session.key = ("test", "vars")
            session.reply_handle = {}
            vars_ = integration.agent_prompt_vars(session)
            assert vars_ == {"integration_prompt": "echo"}
        finally:
            integration.shutdown()
            worker.close()

    def test_send_reply(self, tmp_path):
        """send_reply sends agent_message to worker."""
        integration, worker = _make_integration_with_worker(
            tmp_path, start_run_loop=False
        )
        try:
            session = MagicMock()
            session.key = ("test", "reply")
            integration.send_reply(session, "hello from agent")
            msg = worker.recv(timeout=5)
            assert msg is not None
            assert msg["type"] == "agent_message"
            assert msg["key"] == ["test", "reply"]
            assert msg["content"] == "hello from agent"
        finally:
            integration.shutdown()
            worker.close()

    def test_on_session_start_and_end(self, tmp_path):
        """on_session_start/end send correct messages."""
        integration, worker = _make_integration_with_worker(
            tmp_path, start_run_loop=False
        )
        try:
            session = MagicMock()
            session.key = ("test", "lifecycle")
            integration._states[session.key] = SessionState(session=session)

            integration.on_session_start(session)
            msg = worker.recv(timeout=5)
            assert msg is not None
            assert msg["type"] == "session_started"
            assert msg["key"] == ["test", "lifecycle"]

            integration.on_session_end(session)
            msg = worker.recv(timeout=5)
            assert msg is not None
            assert msg["type"] == "session_ended"
            assert session.key not in integration._states
        finally:
            integration.shutdown()
            worker.close()

    def test_create_session_flow(self, tmp_path):
        """Worker sending create_session creates a Session."""
        integration, worker = _make_integration_with_worker(tmp_path)
        try:
            with patch(
                "foreman.session.Session.start",
                autospec=True,
            ) as mock_start:
                # start() must set _instance_ready so _handle_create_session
                # doesn't block for the full 300s timeout.
                mock_start.side_effect = lambda self, config, sm: (
                    self._instance_ready.set()
                )
                integration._handle_create_session(
                    {
                        "key": ["sandboxed", "user123"],
                        "reply_handle": {"chat_id": "user123"},
                    }
                )
                assert ("sandboxed", "user123") in integration._states
                session = integration._states[("sandboxed", "user123")].session
                assert session.key == ("sandboxed", "user123")
                mock_start.assert_called_once()
        finally:
            integration.shutdown()
            worker.close()

    def test_create_session_dedup(self, tmp_path):
        """Duplicate create_session for same key is ignored."""
        integration, worker = _make_integration_with_worker(tmp_path)
        try:
            with patch(
                "foreman.session.Session.start",
                autospec=True,
            ) as mock_start:
                mock_start.side_effect = lambda self, config, sm: (
                    self._instance_ready.set()
                )
                integration._handle_create_session(
                    {"key": ["dup", "key"], "reply_handle": {}}
                )
                integration._handle_create_session(
                    {"key": ["dup", "key"], "reply_handle": {}}
                )
                assert len(integration._states) == 1
        finally:
            integration.shutdown()
            worker.close()

    def test_user_message_forwarded(self, tmp_path):
        """Worker user_message is forwarded to the session."""
        integration, worker = _make_integration_with_worker(tmp_path)
        try:
            mock_session = MagicMock()
            mock_session.key = ("test", "msg")
            mock_session.channel = MagicMock()  # Mark session as ready
            integration._states[("test", "msg")] = SessionState(session=mock_session)

            integration._handle_user_message(
                {
                    "key": ["test", "msg"],
                    "message": {
                        "author": "bob",
                        "content": "hello",
                        "timestamp": "2025-01-01",
                    },
                }
            )
            mock_session.on_user_message.assert_called_once()
            msg = mock_session.on_user_message.call_args[0][0]
            assert msg.author == "bob"
            assert msg.content == "hello"
        finally:
            integration.shutdown()
            worker.close()

    def test_user_message_unknown_session(self, tmp_path):
        """user_message for unknown session is logged but doesn't crash."""
        integration, worker = _make_integration_with_worker(tmp_path)
        try:
            # Should not raise
            integration._handle_user_message(
                {
                    "key": ["unknown", "key"],
                    "message": {"author": "x", "content": "y", "timestamp": "z"},
                }
            )
        finally:
            integration.shutdown()
            worker.close()

    def test_shutdown_sends_message_and_stops(self, tmp_path):
        """shutdown() sends shutdown message to worker."""
        integration, worker = _make_integration_with_worker(
            tmp_path, start_run_loop=False
        )
        with patch("foreman.integrations.sandboxed._stop_container") as mock_stop:
            integration.shutdown()
            mock_stop.assert_called_once_with("test-container")

        msg = worker.recv(timeout=2)
        assert msg is not None
        assert msg["type"] == "shutdown"
        worker.close()

    def test_missing_container_setting(self, tmp_path):
        """from_entry raises KeyError when container setting is missing."""
        config = _make_config(tmp_path)
        profile = config.profiles["test"]
        session_manager = SessionManager()

        with pytest.raises(KeyError, match="container"):
            Integration.from_entry(
                config=config,
                settings={},
                profile=profile,
                session_manager=session_manager,
            )


# ---------------------------------------------------------------------------
# Tests: PendingRequest
# ---------------------------------------------------------------------------


class TestPendingRequest:
    def test_event_signal(self):
        pr = PendingRequest()
        assert not pr.event.is_set()
        pr.response = {"result": "ok"}
        pr.event.set()
        assert pr.event.wait(timeout=1)
        assert pr.response == {"result": "ok"}


# ---------------------------------------------------------------------------
# Tests: Reconnection
# ---------------------------------------------------------------------------


class TestReconnect:
    def test_on_worker_disconnect_kills_sessions(self, tmp_path):
        """_on_worker_disconnect kills all sessions and fails pending requests."""
        integration, worker = _make_integration_with_worker(
            tmp_path, start_run_loop=False
        )
        try:
            s1 = MagicMock()
            s1.key = ("test", "s1")
            s2 = MagicMock()
            s2.key = ("test", "s2")
            integration._states[s1.key] = SessionState(session=s1)
            integration._states[s2.key] = SessionState(session=s2)

            pending = PendingRequest()
            integration._pending["req123"] = pending

            integration._on_worker_disconnect()

            s1.request_shutdown.assert_called_once_with("worker disconnected")
            s2.request_shutdown.assert_called_once_with("worker disconnected")
            assert len(integration._states) == 0
            assert pending.event.is_set()
            assert pending.response == {"error": "worker disconnected"}
            assert len(integration._pending) == 0
            assert integration._channel.is_closed
        finally:
            worker.close()
            integration._server_sock.close()

    def test_reconnect_gives_up_on_shutdown(self, tmp_path):
        """_reconnect_worker returns False immediately when shutdown is set."""
        integration, worker = _make_integration_with_worker(
            tmp_path, start_run_loop=False
        )
        integration._channel.close()
        worker.close()

        integration._shutdown.set()
        result = integration._reconnect_worker()
        assert result is False
        integration._server_sock.close()

    def test_reconnect_gives_up_if_container_gone(self, tmp_path):
        """_reconnect_worker gives up if the container no longer exists."""
        integration, worker = _make_integration_with_worker(
            tmp_path, start_run_loop=False
        )
        integration._channel.close()
        worker.close()

        with patch("foreman.integrations.sandboxed.incus") as mock_incus:
            mock_incus.instance_exists.return_value = False
            result = integration._reconnect_worker()
            assert result is False
            mock_incus.instance_exists.assert_called_once_with("test-container")
        integration._server_sock.close()

    def test_reconnect_success(self, tmp_path):
        """_reconnect_worker waits and accepts a new worker connection."""
        integration, worker1 = _make_integration_with_worker(
            tmp_path, start_run_loop=False
        )
        integration._channel.close()
        worker1.close()

        # The server socket and auth secret are the same as the original
        # connection, so a new FakeWorker can just connect directly.
        port = integration._server_sock.getsockname()[1]
        secret = integration._auth_secret

        def _new_worker_connect():
            time.sleep(0.1)
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.connect(("127.0.0.1", port))
            _send_line(s, {"type": "auth", "secret": secret})
            rfile = s.makefile("r", encoding="utf-8")
            auth_resp = json.loads(rfile.readline())
            assert auth_resp["type"] == "auth_ok"
            init_msg = json.loads(rfile.readline())
            assert init_msg["type"] == "init"
            _send_line(
                s,
                {"type": "ready", "self_identifier": "reconnected-worker"},
            )
            return s

        new_sock = [None]

        def _connect_thread():
            new_sock[0] = _new_worker_connect()

        t = threading.Thread(target=_connect_thread, daemon=True)
        t.start()

        result = integration._reconnect_worker()
        t.join(timeout=5)

        assert result is True
        assert integration.self_identifier == "reconnected-worker"
        assert not integration._channel.is_closed

        if new_sock[0]:
            new_sock[0].close()
        integration.shutdown()

    def test_run_loop_reconnects_on_disconnect(self, tmp_path):
        """The run loop reconnects when the worker disconnects mid-operation."""
        integration, worker1 = _make_integration_with_worker(
            tmp_path, start_run_loop=False
        )

        # Add a session that should be killed on disconnect.
        mock_session = MagicMock()
        mock_session.key = ("test", "sess")
        mock_session.channel = MagicMock()
        integration._states[("test", "sess")] = SessionState(session=mock_session)

        reconnect_called = threading.Event()

        def _mock_reconnect():
            reconnect_called.set()
            # Signal shutdown so the run loop exits after reconnect attempt.
            integration._shutdown.set()
            return False

        integration._reconnect_worker = _mock_reconnect

        # Start the run loop in a background thread.
        run_thread = threading.Thread(target=integration.run, daemon=True)
        run_thread.start()

        # Give the run loop time to enter recv().
        time.sleep(0.2)

        # Force-close the TCP connection so the integration sees EOF.
        # shutdown(SHUT_RDWR) sends FIN immediately, even if makefile()
        # refs keep the fd alive.
        import contextlib

        if worker1._sock:
            with contextlib.suppress(OSError):
                worker1._sock.shutdown(socket.SHUT_RDWR)
        worker1.close()

        # Wait for the run loop to detect disconnect and call _reconnect.
        assert reconnect_called.wait(timeout=5)
        run_thread.join(timeout=5)

        # Session should have been killed.
        mock_session.request_shutdown.assert_called_once_with("worker disconnected")
        integration._server_sock.close()
