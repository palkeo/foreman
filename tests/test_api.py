"""Tests for the HTTP API server: session endpoints and authentication."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from unittest.mock import MagicMock

import pytest
from fake_integration import FakeIntegration as _FakeIntegration

from foreman.api import start_api_server
from foreman.config import ProfileConfig
from foreman.session import Session, SessionManager


def _make_session(integration=None) -> Session:
    return Session(
        name="test-1",
        key=("s", "t"),
        reply_handle={"type": "stream"},
        integration=integration or _FakeIntegration(),
        profile=ProfileConfig(template="foreman-template-anthropic"),
        audit_log=MagicMock(),
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def session_manager():
    return SessionManager()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestAuthentication:
    def test_unknown_path_returns_404(self, session_manager):
        server = start_api_server(session_manager, 0)
        port = server.server_address[1]
        try:
            req = urllib.request.Request(
                f"http://localhost:{port}/unknown/path",
            )
            try:
                urllib.request.urlopen(req)
                pytest.fail("Expected 404")
            except urllib.error.HTTPError as e:
                assert e.code == 404
        finally:
            server.shutdown()


class TestSessionMessage:
    def test_post_message_sends_reply(self, session_manager):
        """POST /session/message calls integration.send_reply with the content."""
        integration = _FakeIntegration()
        session = _make_session(integration=integration)
        session_manager.register(session)

        server = start_api_server(session_manager, 0)
        port = server.server_address[1]

        try:
            body = json.dumps({"content": "hello from agent"}).encode()
            req = urllib.request.Request(
                f"http://localhost:{port}/session/message",
                data=body,
                headers={
                    "Authorization": f"Bearer {session.secret}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                data = json.loads(resp.read())

            assert resp.status == 200
            assert data["status"] == "sent"
            assert "hello from agent" in integration.replies

            # Verify the audit log event format
            session.audit_log.log.assert_called_once_with(
                "agent_message", type="api_message", message="hello from agent"
            )
        finally:
            server.shutdown()

    def test_post_message_empty_body_returns_400(self, session_manager):
        """POST /session/message with empty content returns 400."""
        session = _make_session()
        session_manager.register(session)

        server = start_api_server(session_manager, 0)
        port = server.server_address[1]

        try:
            body = json.dumps({"content": ""}).encode()
            req = urllib.request.Request(
                f"http://localhost:{port}/session/message",
                data=body,
                headers={
                    "Authorization": f"Bearer {session.secret}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            try:
                urllib.request.urlopen(req)
                pytest.fail("Expected 400")
            except urllib.error.HTTPError as e:
                assert e.code == 400
        finally:
            server.shutdown()

    def test_post_message_unauthenticated_returns_401(self, session_manager):
        """POST /session/message without valid auth returns 401."""
        server = start_api_server(session_manager, 0)
        port = server.server_address[1]

        try:
            body = json.dumps({"content": "hello"}).encode()
            req = urllib.request.Request(
                f"http://localhost:{port}/session/message",
                data=body,
                headers={
                    "Authorization": "Bearer bad-secret",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            try:
                urllib.request.urlopen(req)
                pytest.fail("Expected 401")
            except urllib.error.HTTPError as e:
                assert e.code == 401
        finally:
            server.shutdown()
