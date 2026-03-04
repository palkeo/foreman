"""Tests for the session management API endpoints."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from unittest.mock import MagicMock

import pytest
from fake_integration import FakeIntegration

from foreman.api import start_api_server
from foreman.channel import SessionChannel
from foreman.config import ProfileConfig
from foreman.session import Session, SessionManager, Verbosity


def _make_session(integration=None, profile=None) -> Session:
    return Session(
        name="test-session-1",
        key=("s", "t"),
        reply_handle={"type": "stream"},
        integration=integration or FakeIntegration(),
        profile=profile or ProfileConfig(template="test-template", max_runtime=600),
        audit_log=MagicMock(),
    )


@pytest.fixture
def session_manager():
    return SessionManager()


@pytest.fixture
def api_server(session_manager):
    """Start API server on a random port."""
    server = start_api_server(session_manager, 0)
    port = server.server_address[1]
    yield port
    server.shutdown()


@pytest.fixture
def session_with_deadline(session_manager):
    """Create and register a session with a realistic deadline."""
    session = _make_session()
    session.deadline = time.monotonic() + 300  # 5 minutes remaining
    session.original_timeout = 600
    session.channel = MagicMock(spec=SessionChannel)
    session_manager.register(session)
    return session


def _get(port, path, secret):
    req = urllib.request.Request(
        f"http://localhost:{port}{path}",
        headers={"Authorization": f"Bearer {secret}"},
    )
    with urllib.request.urlopen(req) as resp:
        return resp.status, json.loads(resp.read())


def _post(port, path, secret, body=None):
    data = json.dumps(body).encode() if body else b"{}"
    req = urllib.request.Request(
        f"http://localhost:{port}{path}",
        data=data,
        headers={
            "Authorization": f"Bearer {secret}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req) as resp:
        return resp.status, json.loads(resp.read())


def _expect_error(port, path, secret, method="GET", body=None, expected_status=401):
    data = json.dumps(body).encode() if body else None
    headers = {"Authorization": f"Bearer {secret}"}
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        f"http://localhost:{port}{path}",
        data=data,
        headers=headers,
        method=method,
    )
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        urllib.request.urlopen(req)
    assert exc_info.value.code == expected_status


# ---------------------------------------------------------------------------
# Tests: Authentication
# ---------------------------------------------------------------------------


class TestAuthentication:
    def test_invalid_secret_returns_401(self, api_server):
        _expect_error(api_server, "/session/runtime", "bad-secret", expected_status=401)

    def test_missing_auth_header_returns_401(self, api_server):
        req = urllib.request.Request(f"http://localhost:{api_server}/session/runtime")
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)
        assert exc_info.value.code == 401


# ---------------------------------------------------------------------------
# Tests: GET /session/runtime
# ---------------------------------------------------------------------------


class TestGetRuntime:
    def test_returns_timing_info(self, api_server, session_with_deadline):
        status, data = _get(
            api_server, "/session/runtime", session_with_deadline.secret
        )
        assert status == 200
        assert "started_seconds_ago" in data
        assert "remaining_seconds" in data
        assert data["started_seconds_ago"] >= 0
        assert data["remaining_seconds"] > 0
        assert data["remaining_seconds"] <= 300

    def test_remaining_decreases(self, api_server, session_with_deadline):
        _, data1 = _get(api_server, "/session/runtime", session_with_deadline.secret)
        time.sleep(0.1)
        _, data2 = _get(api_server, "/session/runtime", session_with_deadline.secret)
        assert data2["remaining_seconds"] <= data1["remaining_seconds"]


# ---------------------------------------------------------------------------
# Tests: GET/POST /session/verbosity
# ---------------------------------------------------------------------------


class TestVerbosity:
    def test_get_returns_current_state(self, api_server, session_with_deadline):
        status, data = _get(
            api_server, "/session/verbosity", session_with_deadline.secret
        )
        assert status == 200
        assert data["verbosity"] == "show_final"

    def test_post_show_intermediate(self, api_server, session_with_deadline):
        status, data = _post(
            api_server,
            "/session/verbosity",
            session_with_deadline.secret,
            {"verbosity": "show_intermediate"},
        )
        assert status == 200
        assert data["verbosity"] == "show_intermediate"
        assert session_with_deadline.verbosity is Verbosity.SHOW_INTERMEDIATE

    def test_post_show_final(self, api_server, session_with_deadline):
        session_with_deadline.verbosity = Verbosity.SHOW_INTERMEDIATE
        status, data = _post(
            api_server,
            "/session/verbosity",
            session_with_deadline.secret,
            {"verbosity": "show_final"},
        )
        assert status == 200
        assert data["verbosity"] == "show_final"
        assert session_with_deadline.verbosity is Verbosity.SHOW_FINAL

    def test_post_invalid_body(self, api_server, session_with_deadline):
        _expect_error(
            api_server,
            "/session/verbosity",
            session_with_deadline.secret,
            method="POST",
            body={"verbosity": "invalid"},
            expected_status=400,
        )

    def test_post_missing_field(self, api_server, session_with_deadline):
        _expect_error(
            api_server,
            "/session/verbosity",
            session_with_deadline.secret,
            method="POST",
            body={},
            expected_status=400,
        )

    def test_roundtrip(self, api_server, session_with_deadline):
        """Set show_intermediate, verify via GET, set show_final, verify."""
        _post(
            api_server,
            "/session/verbosity",
            session_with_deadline.secret,
            {"verbosity": "show_intermediate"},
        )
        _, data = _get(api_server, "/session/verbosity", session_with_deadline.secret)
        assert data["verbosity"] == "show_intermediate"

        _post(
            api_server,
            "/session/verbosity",
            session_with_deadline.secret,
            {"verbosity": "show_final"},
        )
        _, data = _get(api_server, "/session/verbosity", session_with_deadline.secret)
        assert data["verbosity"] == "show_final"


# ---------------------------------------------------------------------------
# Tests: POST /session/shutdown
# ---------------------------------------------------------------------------


class TestShutdown:
    def test_sets_reason(self, api_server, session_with_deadline):
        assert not session_with_deadline.shutdown.is_set()
        status, data = _post(
            api_server,
            "/session/shutdown",
            session_with_deadline.secret,
            {"reason": "all done"},
        )
        assert status == 200
        assert data["status"] == "shutdown_requested"
        assert session_with_deadline.shutdown.signal.reason == "all done"
        assert session_with_deadline.shutdown.is_set()

    def test_without_reason(self, api_server, session_with_deadline):
        status, _data = _post(
            api_server,
            "/session/shutdown",
            session_with_deadline.secret,
            {},
        )
        assert status == 200
        assert session_with_deadline.shutdown.is_set()

    def test_empty_body(self, api_server, session_with_deadline):
        """Empty JSON body should still work."""
        status, _data = _post(
            api_server,
            "/session/shutdown",
            session_with_deadline.secret,
        )
        assert status == 200
        assert session_with_deadline.shutdown.is_set()


# ---------------------------------------------------------------------------
# Tests: GET /session/about
# ---------------------------------------------------------------------------


class TestGetAbout:
    def test_returns_all_fields(self, api_server, session_with_deadline):
        status, data = _get(api_server, "/session/about", session_with_deadline.secret)
        assert status == 200
        assert "version" in data
        assert "commit" in data
        assert data["started_seconds_ago"] >= 0
        assert data["remaining_seconds"] > 0
        assert data["total_cost_usd"] == 0.0

    def test_reflects_accumulated_cost(self, api_server, session_with_deadline):
        session_with_deadline.total_cost_usd += 1.5
        session_with_deadline.total_cost_usd += 0.3
        status, data = _get(api_server, "/session/about", session_with_deadline.secret)
        assert status == 200
        assert abs(data["total_cost_usd"] - 1.8) < 1e-6

    def test_old_endpoints_return_404(self, api_server, session_with_deadline):
        for path in ("/session/version", "/session/cost"):
            _expect_error(
                api_server,
                path,
                session_with_deadline.secret,
                expected_status=404,
            )


# ---------------------------------------------------------------------------
# Tests: Unknown endpoint
# ---------------------------------------------------------------------------


class TestUnknownEndpoint:
    def test_unknown_path_returns_404(self, api_server, session_with_deadline):
        _expect_error(
            api_server,
            "/session/nonexistent",
            session_with_deadline.secret,
            expected_status=404,
        )
