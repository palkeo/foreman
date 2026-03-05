"""Tests for the web_server integration.

Tests use a temporary SQLite database and mock the session machinery.
No real containers are needed.
"""

from __future__ import annotations

import base64
import json
import queue
import threading
import time
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from foreman.config import Config, ProfileConfig
from foreman.integrations.web_server import Integration, Message, WebSessionInfo
from foreman.integrations.web_server.db import WebDatabase
from foreman.integrations.web_server.server import SSEBroker
from foreman.session import SessionManager

TEMPLATE_NAME = "foreman-template-anthropic"
LOG_ROOT = Path("/tmp/foreman-test-logs")


def _make_config(tmp_path: Path) -> Config:
    return Config(
        profiles={"sandbox": ProfileConfig(template=TEMPLATE_NAME, name="sandbox")},
        integrations=[],
        data_root=tmp_path,
    )


def _make_integration(tmp_path: Path) -> Integration:
    config = _make_config(tmp_path)
    sm = SessionManager()
    return Integration(
        config=config,
        profile=config.profiles["sandbox"],
        session_manager=sm,
        port=0,
        username="admin",
        password="secret",
    )


# ---------------------------------------------------------------------------
# Database tests
# ---------------------------------------------------------------------------


class TestWebDatabase:
    def test_create_and_get_conversation(self, tmp_path):
        db = WebDatabase(tmp_path / "test.db")
        conv = db.create_conversation("Hello")
        assert conv["title"] == "Hello"
        assert conv["id"] is not None

        fetched = db.get_conversation(conv["id"])
        assert fetched is not None
        assert fetched["title"] == "Hello"

    def test_list_conversations(self, tmp_path):
        db = WebDatabase(tmp_path / "test.db")
        db.create_conversation("First")
        db.create_conversation("Second")
        convs = db.list_conversations()
        assert len(convs) == 2
        # Newest first
        assert convs[0]["title"] == "Second"
        assert convs[1]["title"] == "First"

    def test_add_and_get_messages(self, tmp_path):
        db = WebDatabase(tmp_path / "test.db")
        conv = db.create_conversation("Test")
        msg1 = db.add_message(conv["id"], "user", "Hello")
        msg2 = db.add_message(conv["id"], "assistant", "Hi there!")
        assert msg1["role"] == "user"
        assert msg2["role"] == "assistant"

        messages = db.get_messages(conv["id"])
        assert len(messages) == 2
        assert messages[0]["content"] == "Hello"
        assert messages[1]["content"] == "Hi there!"

    def test_delete_conversation_cascades_messages(self, tmp_path):
        db = WebDatabase(tmp_path / "test.db")
        conv = db.create_conversation("Test")
        db.add_message(conv["id"], "user", "Hello")
        db.add_message(conv["id"], "assistant", "Hi")

        result = db.delete_conversation(conv["id"])
        assert result is True
        assert db.get_conversation(conv["id"]) is None
        assert db.get_messages(conv["id"]) == []

    def test_delete_nonexistent_conversation(self, tmp_path):
        db = WebDatabase(tmp_path / "test.db")
        assert db.delete_conversation(999) is False

    def test_get_nonexistent_conversation(self, tmp_path):
        db = WebDatabase(tmp_path / "test.db")
        assert db.get_conversation(999) is None

    def test_update_conversation_session(self, tmp_path):
        db = WebDatabase(tmp_path / "test.db")
        conv = db.create_conversation("Test")
        assert conv["session_name"] is None

        db.update_conversation_session(conv["id"], "sandbox-web_server-1")
        fetched = db.get_conversation(conv["id"])
        assert fetched["session_name"] == "sandbox-web_server-1"


# ---------------------------------------------------------------------------
# SSEBroker tests
# ---------------------------------------------------------------------------


class TestSSEBroker:
    def test_subscribe_and_publish(self):
        broker = SSEBroker()
        q = broker.subscribe(1)
        broker.publish(1, {"type": "message", "content": "hello"})
        event = q.get(timeout=1)
        assert event["type"] == "message"
        assert event["content"] == "hello"

    def test_unsubscribe_stops_delivery(self):
        broker = SSEBroker()
        q = broker.subscribe(1)
        broker.unsubscribe(1, q)
        broker.publish(1, {"type": "message"})
        with pytest.raises(queue.Empty):
            q.get(timeout=0.1)

    def test_resubscribe_replaces_queue(self):
        broker = SSEBroker()
        q1 = broker.subscribe(1)
        q2 = broker.subscribe(1)
        assert q1 is not q2
        # Events go to the new queue, not the old one
        broker.publish(1, {"type": "message"})
        event = q2.get(timeout=1)
        assert event["type"] == "message"
        with pytest.raises(queue.Empty):
            q1.get(timeout=0.1)

    def test_stale_unsubscribe_does_not_remove_new_queue(self):
        broker = SSEBroker()
        q1 = broker.subscribe(1)
        q2 = broker.subscribe(1)  # replaces q1
        broker.unsubscribe(1, q1)  # stale handler cleans up
        # New queue should still work
        broker.publish(1, {"type": "message"})
        event = q2.get(timeout=1)
        assert event["type"] == "message"

    def test_publish_to_nonexistent_is_noop(self):
        broker = SSEBroker()
        # Should not raise
        broker.publish(999, {"type": "message"})

    def test_full_queue_drops_message(self):
        broker = SSEBroker()
        q = broker.subscribe(1)
        # Fill the queue
        for i in range(256):
            broker.publish(1, {"type": "fill", "n": i})
        assert q.full()
        # Next publish should drop (not raise)
        broker.publish(1, {"type": "dropped"})
        assert q.qsize() == 256


# ---------------------------------------------------------------------------
# Message dataclass tests
# ---------------------------------------------------------------------------


class TestMessage:
    def test_to_json(self):
        msg = Message(author="user", content="hello", timestamp="2024-01-01T00:00:00")
        d = msg.to_json()
        assert d["author"] == "user"
        assert d["content"] == "hello"
        assert d["timestamp"] == "2024-01-01T00:00:00"

    def test_to_agent(self):
        msg = Message(author="user", content="hello", timestamp="2024-01-01T00:00:00")
        assert msg.to_agent() == "[user] hello"


# ---------------------------------------------------------------------------
# Integration.from_entry tests
# ---------------------------------------------------------------------------


class TestIntegrationFromEntry:
    def _make_args(self, settings):
        config = Config(
            profiles={"sandbox": ProfileConfig(template="t", name="sandbox")},
            integrations=[],
        )
        return config, settings, config.profiles["sandbox"], SessionManager()

    def test_creates_from_valid_settings(self):
        integration = Integration.from_entry(
            *self._make_args({"port": 8888, "username": "u", "password": "p"})
        )
        assert integration.port == 8888
        assert integration.username == "u"
        assert integration.password == "p"

    def test_rejects_missing_port(self):
        with pytest.raises(KeyError, match="port"):
            Integration.from_entry(*self._make_args({"username": "u", "password": "p"}))

    def test_rejects_missing_username(self):
        with pytest.raises(KeyError, match="username"):
            Integration.from_entry(*self._make_args({"port": 8888, "password": "p"}))

    def test_rejects_missing_password(self):
        with pytest.raises(KeyError, match="password"):
            Integration.from_entry(*self._make_args({"port": 8888, "username": "u"}))

    def test_rejects_invalid_port(self):
        with pytest.raises(ValueError, match="port"):
            Integration.from_entry(
                *self._make_args({"port": "8888", "username": "u", "password": "p"})
            )

    def test_rejects_port_out_of_range(self):
        with pytest.raises(ValueError, match="port"):
            Integration.from_entry(
                *self._make_args({"port": 99999, "username": "u", "password": "p"})
            )


# ---------------------------------------------------------------------------
# Integration protocol method tests
# ---------------------------------------------------------------------------


class TestIntegrationProtocol:
    def _setup(self, tmp_path):
        integration = _make_integration(tmp_path)
        integration.db = WebDatabase(tmp_path / "test.db")
        integration.sse_broker = SSEBroker()
        return integration

    def test_send_reply_stores_message_and_publishes_sse(self, tmp_path):
        integration = self._setup(tmp_path)
        conv = integration.db.create_conversation("Test")
        q = integration.sse_broker.subscribe(conv["id"])

        session = MagicMock()
        session.reply_handle = {"conversation_id": conv["id"], "title": "Test"}

        integration.send_reply(session, "Hello from agent!")

        messages = integration.db.get_messages(conv["id"])
        assert len(messages) == 1
        assert messages[0]["role"] == "assistant"
        assert messages[0]["content"] == "Hello from agent!"

        event = q.get(timeout=1)
        assert event["type"] == "message"
        assert event["message"]["content"] == "Hello from agent!"

    def test_fetch_context_returns_messages(self, tmp_path):
        integration = self._setup(tmp_path)
        conv = integration.db.create_conversation("Test")
        integration.db.add_message(conv["id"], "user", "Hi")
        integration.db.add_message(conv["id"], "assistant", "Hello")

        session = MagicMock()
        session.reply_handle = {"conversation_id": conv["id"], "title": "Test"}

        messages, _token = integration.fetch_context(session)
        assert len(messages) == 2
        assert messages[0].author == "user"
        assert messages[1].author == "assistant"

    def test_agent_prompt_vars(self, tmp_path):
        integration = self._setup(tmp_path)
        session = MagicMock()
        session.reply_handle = {"conversation_id": 1, "title": "My Chat"}

        vars = integration.agent_prompt_vars(session)
        assert "integration_prompt" in vars
        assert "My Chat" in vars["integration_prompt"]

    def test_on_session_end_cleans_up_session(self, tmp_path):
        integration = self._setup(tmp_path)
        conv = integration.db.create_conversation("Test")
        integration.db.update_conversation_session(conv["id"], "test-session-1")
        q = integration.sse_broker.subscribe(conv["id"])

        session = MagicMock()
        session.reply_handle = {"conversation_id": conv["id"], "title": "Test"}
        session.key = (str(conv["id"]),)

        # Register in sessions dict
        integration.sessions[session.key] = WebSessionInfo(
            session=session, conversation_id=conv["id"]
        )

        integration.on_session_end(session)

        # Conversation still exists, session_name is cleared
        fetched = integration.db.get_conversation(conv["id"])
        assert fetched["session_name"] is None
        assert session.key not in integration.sessions

        event = q.get(timeout=1)
        assert event["type"] == "session_ended"


# ---------------------------------------------------------------------------
# HTTP server tests
# ---------------------------------------------------------------------------


def _auth_header(username="admin", password="secret"):
    creds = base64.b64encode(f"{username}:{password}".encode()).decode()
    return f"Basic {creds}"


@pytest.fixture
def server_fixture(tmp_path):
    """Start a real HTTP server on a random port and yield (url, integration)."""
    integration = _make_integration(tmp_path)
    integration.db = WebDatabase(tmp_path / "test.db")
    integration.sse_broker = SSEBroker()
    integration.port = 0  # OS-assigned

    from foreman.integrations.web_server.server import ThreadingHTTPServer, WebHandler

    handler_class = type("TestHandler", (WebHandler,), {"integration": integration})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_class)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    yield base_url, integration

    server.shutdown()


def _request(url, method="GET", body=None, auth=True):
    """Make an HTTP request and return (status, parsed_json_body)."""
    headers = {}
    if auth:
        headers["Authorization"] = _auth_header()
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        resp = urllib.request.urlopen(req)
        return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body_text = e.read().decode() if e.fp else ""
        try:
            return e.code, json.loads(body_text)
        except json.JSONDecodeError:
            return e.code, body_text


class TestHTTPAuth:
    def test_rejects_missing_auth(self, server_fixture):
        url, _ = server_fixture
        status, _ = _request(f"{url}/api/conversations", auth=False)
        assert status == 401

    def test_rejects_wrong_credentials(self, server_fixture):
        url, _ = server_fixture
        req = urllib.request.Request(f"{url}/api/conversations")
        req.add_header("Authorization", _auth_header("wrong", "creds"))
        with pytest.raises(urllib.error.HTTPError, match="401"):
            urllib.request.urlopen(req)

    def test_accepts_correct_credentials(self, server_fixture):
        url, _ = server_fixture
        status, body = _request(f"{url}/api/conversations")
        assert status == 200
        assert isinstance(body, list)


class TestHTTPAPI:
    def test_get_root_serves_html(self, server_fixture):
        url, _ = server_fixture
        req = urllib.request.Request(url + "/")
        req.add_header("Authorization", _auth_header())
        resp = urllib.request.urlopen(req)
        assert resp.status == 200
        content = resp.read().decode()
        assert "<!DOCTYPE html>" in content

    def test_get_style_css(self, server_fixture):
        url, _ = server_fixture
        req = urllib.request.Request(url + "/style.css")
        req.add_header("Authorization", _auth_header())
        resp = urllib.request.urlopen(req)
        assert resp.status == 200
        assert "text/css" in resp.headers.get("Content-Type", "")
        content = resp.read().decode()
        assert "--bg-primary" in content

    def test_get_app_js(self, server_fixture):
        url, _ = server_fixture
        req = urllib.request.Request(url + "/app.js")
        req.add_header("Authorization", _auth_header())
        resp = urllib.request.urlopen(req)
        assert resp.status == 200
        assert "javascript" in resp.headers.get("Content-Type", "")
        content = resp.read().decode()
        assert "loadConversations" in content

    def test_create_conversation(self, server_fixture):
        url, _ = server_fixture
        status, conv = _request(
            f"{url}/api/conversations", method="POST", body={"title": "Test Conv"}
        )
        assert status == 201
        assert conv["title"] == "Test Conv"

    def test_list_conversations(self, server_fixture):
        url, _ = server_fixture
        _request(f"{url}/api/conversations", method="POST", body={"title": "A"})
        _request(f"{url}/api/conversations", method="POST", body={"title": "B"})
        status, convs = _request(f"{url}/api/conversations")
        assert status == 200
        assert len(convs) == 2

    def test_send_message_and_list(self, server_fixture):
        url, _integration = server_fixture
        # Patch run_session to not actually start a container
        with patch("foreman.integrations.web_server.session_module.run_session"):
            _, conv = _request(
                f"{url}/api/conversations", method="POST", body={"title": "Chat"}
            )
            status, msg = _request(
                f"{url}/api/conversations/{conv['id']}/messages",
                method="POST",
                body={"content": "Hello!"},
            )
            assert status == 200
            assert msg["role"] == "user"
            assert msg["content"] == "Hello!"

            status, messages = _request(
                f"{url}/api/conversations/{conv['id']}/messages"
            )
            assert status == 200
            assert len(messages) == 1

    def test_end_session(self, server_fixture):
        url, integration = server_fixture
        _, conv = _request(
            f"{url}/api/conversations", method="POST", body={"title": "Active"}
        )
        status, result = _request(
            f"{url}/api/conversations/{conv['id']}", method="DELETE"
        )
        assert status == 200
        assert result["status"] == "ok"

        # Conversation is still present (never deleted or ended)
        fetched = integration.db.get_conversation(conv["id"])
        assert fetched is not None

    def test_send_empty_message_rejected(self, server_fixture):
        url, _ = server_fixture
        _, conv = _request(
            f"{url}/api/conversations", method="POST", body={"title": "T"}
        )
        status, _body = _request(
            f"{url}/api/conversations/{conv['id']}/messages",
            method="POST",
            body={"content": ""},
        )
        assert status == 400

    def test_send_to_nonexistent_conversation(self, server_fixture):
        url, _ = server_fixture
        with patch("foreman.integrations.web_server.session_module.run_session"):
            status, _ = _request(
                f"{url}/api/conversations/9999/messages",
                method="POST",
                body={"content": "hello"},
            )
            assert status == 404


class TestSSEIntegration:
    def test_sse_receives_messages(self, server_fixture):
        """Connect to SSE, publish via broker, verify the SSE frame arrives."""
        url, integration = server_fixture
        conv = integration.db.create_conversation("SSE Test")
        conv_id = conv["id"]

        received = []
        ready = threading.Event()

        def sse_reader():
            req = urllib.request.Request(f"{url}/api/conversations/{conv_id}/events")
            req.add_header("Authorization", _auth_header())
            resp = urllib.request.urlopen(req)
            ready.set()
            for line in resp:
                line = line.decode().strip()
                if line.startswith("data: "):
                    data = json.loads(line[6:])
                    received.append(data)
                    if len(received) >= 1:
                        break

        thread = threading.Thread(target=sse_reader, daemon=True)
        thread.start()

        # Wait for SSE connection to establish
        ready.wait(timeout=5)
        time.sleep(0.2)  # Small buffer for subscription

        # Publish a message through the broker
        msg_row = integration.db.add_message(conv_id, "assistant", "SSE hello!")
        integration.sse_broker.publish(
            conv_id,
            {
                "type": "message",
                "message": msg_row,
            },
        )

        thread.join(timeout=5)
        assert len(received) == 1
        assert received[0]["type"] == "message"
        assert received[0]["message"]["content"] == "SSE hello!"
