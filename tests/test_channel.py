"""Tests for the TCP channel server."""

from __future__ import annotations

import json
import socket
import threading
from unittest.mock import MagicMock

import pytest

from foreman.channel import ChannelServer, SessionChannel
from foreman.session import Session, SessionManager


def _make_session(session_mgr: SessionManager) -> Session:
    """Create and register a minimal session."""
    session = Session(
        name="test-ch",
        key=("s", "t"),
        reply_handle={"type": "stream"},
        integration=MagicMock(),
        profile=MagicMock(),
        audit_log=MagicMock(),
    )
    session_mgr.register(session)
    return session


def _send_line(sock: socket.socket, msg: dict) -> None:
    sock.sendall(json.dumps(msg).encode() + b"\n")


def _recv_line(sock: socket.socket) -> dict:
    data = b""
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("socket closed")
        data += chunk
        if b"\n" in data:
            break
    return json.loads(data.strip())


@pytest.fixture
def channel_env():
    """Create a SessionManager + ChannelServer pair, yield them, then shut down."""
    mgr = SessionManager()
    server = ChannelServer(mgr, port=0)
    server.start()
    yield mgr, server
    server.shutdown()


def _connect_with_callbacks(mgr, server):
    """Register a session, start wait_for_connection in a bg thread, then connect.

    This matches the production flow: register_callbacks is called
    first, then wait_for_connection blocks until the container connects.
    Returns (sock, channel, received_list, closed_event).
    """
    session = _make_session(mgr)
    received = []
    closed = threading.Event()
    result = {}

    server.register_callbacks(
        session.secret,
        on_message=lambda msg: received.append(msg),
        on_close=closed.set,
    )

    def _wait():
        result["channel"] = server.wait_for_connection(
            session.secret,
            timeout=5,
        )

    t = threading.Thread(target=_wait)
    t.start()

    sock = socket.create_connection(("127.0.0.1", server.port), timeout=5)
    _send_line(sock, {"type": "auth", "secret": session.secret})
    _recv_line(sock)  # auth_ok
    t.join(timeout=5)
    return sock, result["channel"], received, closed, session


class TestChannelAuth:
    def test_valid_auth(self, channel_env):
        mgr, server = channel_env
        sock, channel, _, _, _ = _connect_with_callbacks(mgr, server)
        assert isinstance(channel, SessionChannel)
        sock.close()

    def test_invalid_secret_rejected(self, channel_env):
        _mgr, server = channel_env

        sock = socket.create_connection(("127.0.0.1", server.port), timeout=5)
        _send_line(sock, {"type": "auth", "secret": "bad-secret"})
        reply = _recv_line(sock)
        assert reply["type"] == "error"
        assert "invalid" in reply.get("message", "").lower()
        sock.close()

    def test_non_auth_message_rejected(self, channel_env):
        _mgr, server = channel_env

        sock = socket.create_connection(("127.0.0.1", server.port), timeout=5)
        _send_line(sock, {"type": "ready"})
        # Server should close the connection
        data = sock.recv(4096)
        assert data == b""  # closed
        sock.close()


class TestChannelCommunication:
    def test_send_and_callback(self, channel_env):
        import time

        mgr, server = channel_env
        sock, channel, received, _, _ = _connect_with_callbacks(mgr, server)

        # Send from foreman to container
        channel.send_message("hello")
        msg = _recv_line(sock)
        assert msg["type"] == "message"
        assert msg["content"] == "hello"

        # Send from container to foreman — delivered via callback
        _send_line(
            sock, {"type": "sdk_message", "message_type": "agent", "message": "hi"}
        )
        time.sleep(0.1)
        assert len(received) == 1
        assert received[0]["type"] == "sdk_message"
        assert received[0]["message"] == "hi"

        sock.close()

    def test_done_sets_event(self, channel_env):
        import time

        mgr, server = channel_env
        sock, channel, received, _, _ = _connect_with_callbacks(mgr, server)
        assert not channel.done.is_set()

        _send_line(sock, {"type": "done", "message": "finished"})
        time.sleep(0.1)
        assert len(received) == 1
        assert received[0]["type"] == "done"

        # Close socket to simulate container disconnect after done
        sock.close()
        channel.done.wait(timeout=5)
        assert channel.done.is_set()

    def test_send_config(self, channel_env):
        mgr, server = channel_env
        sock, channel, _, _, _ = _connect_with_callbacks(mgr, server)
        channel.send_config(
            system_prompt="be helpful",
            env={"KEY": "val"},
        )

        msg = _recv_line(sock)
        assert msg["type"] == "config"
        assert "prompt" not in msg
        assert msg["system_prompt"] == "be helpful"
        assert msg["env"]["KEY"] == "val"
        assert "history" not in msg

        sock.close()

    def test_send_timeout_warning(self, channel_env):
        mgr, server = channel_env
        sock, channel, _, _, _ = _connect_with_callbacks(mgr, server)
        channel.send_timeout_warning(42)

        msg = _recv_line(sock)
        assert msg["type"] == "message"
        assert "SYSTEM WARNING" in msg["content"]

        sock.close()


class TestChannelServerLifecycle:
    def test_wait_for_connection_timeout(self, channel_env):
        mgr, server = channel_env
        session = _make_session(mgr)

        server.register_callbacks(
            session.secret,
            on_message=lambda msg: None,
            on_close=lambda: None,
        )
        with pytest.raises(TimeoutError):
            server.wait_for_connection(
                session.secret,
                timeout=0.1,
            )

    def test_remove_channel(self, channel_env):
        mgr, server = channel_env
        sock, channel, _, _, session = _connect_with_callbacks(mgr, server)
        server.remove_channel(session.secret)

        assert channel.done.is_set()
        sock.close()

    def test_connection_close_sets_done(self, channel_env):
        mgr, server = channel_env
        sock, channel, _, _, _ = _connect_with_callbacks(mgr, server)
        sock.close()

        channel.done.wait(timeout=5)
        assert channel.done.is_set()

    def test_on_close_callback(self, channel_env):
        mgr, server = channel_env
        sock, _channel, _, closed, _ = _connect_with_callbacks(mgr, server)
        sock.close()

        closed.wait(timeout=5)
        assert closed.is_set()
