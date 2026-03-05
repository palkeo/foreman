"""Tests for the dashboard HTTP server."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from http.server import HTTPServer
from urllib.request import Request, urlopen

import pytest

from foreman.dashboard.server import DashboardHandler

from .mock_sessions import create_mock_logs


@pytest.fixture
def mock_server(tmp_path, monkeypatch):
    """Start a dashboard server with mock data, return (base_url, logs_dir)."""
    now = datetime(2026, 2, 25, 12, 0, 0, tzinfo=UTC)
    logs_dir = create_mock_logs(tmp_path, now=now)

    # Monkeypatch datetime in log_parser so discover_sessions finds our files
    import foreman.dashboard.log_parser as lp

    monkeypatch.setattr(
        lp,
        "datetime",
        type(
            "FakeDT",
            (),
            {
                "now": staticmethod(lambda tz=None: now),
                "fromisoformat": datetime.fromisoformat,
            },
        ),
    )

    DashboardHandler.logs_dir = logs_dir
    DashboardHandler.auth_token = None

    server = HTTPServer(("127.0.0.1", 0), DashboardHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    yield f"http://127.0.0.1:{port}", logs_dir

    server.shutdown()


@pytest.fixture
def authed_server(tmp_path, monkeypatch):
    """Start a dashboard server with auth enabled."""
    now = datetime(2026, 2, 25, 12, 0, 0, tzinfo=UTC)
    logs_dir = create_mock_logs(tmp_path, now=now)

    import foreman.dashboard.log_parser as lp

    monkeypatch.setattr(
        lp,
        "datetime",
        type(
            "FakeDT",
            (),
            {
                "now": staticmethod(lambda tz=None: now),
                "fromisoformat": datetime.fromisoformat,
            },
        ),
    )

    DashboardHandler.logs_dir = logs_dir
    DashboardHandler.auth_token = "test-secret-token"

    server = HTTPServer(("127.0.0.1", 0), DashboardHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    yield f"http://127.0.0.1:{port}", logs_dir

    DashboardHandler.auth_token = None
    server.shutdown()


def _get(url: str, token: str | None = None) -> tuple[int, bytes]:
    """Make a GET request. Returns (status_code, body)."""
    req = Request(url)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        resp = urlopen(req)
        return resp.status, resp.read()
    except Exception as e:
        # urllib raises on non-2xx
        return e.code, e.read()


class TestSessionsAPI:
    def test_list_sessions(self, mock_server):
        base_url, _ = mock_server
        status, body = _get(f"{base_url}/api/sessions?days=1")
        assert status == 200

        data = json.loads(body)
        assert "waiting" in data
        assert "active" in data
        assert "completed" in data
        assert "stats" in data
        assert "users" in data

        # We should have our 7 mock sessions
        total = (
            len(data["waiting"])
            + len(data["active"])
            + len(data["idle"])
            + len(data["completed"])
        )
        assert total == 7

    def test_sessions_stats(self, mock_server):
        base_url, _ = mock_server
        _, body = _get(f"{base_url}/api/sessions?days=1")
        data = json.loads(body)

        assert data["stats"]["waiting_count"] == 1
        assert data["stats"]["active_count"] == 1
        assert data["stats"]["idle_count"] == 1
        # completed + error + timeout = 4
        assert data["stats"]["completed_count"] == 4

    def test_filter_by_user(self, mock_server):
        base_url, _ = mock_server
        _, body = _get(f"{base_url}/api/sessions?days=1&user=alice")
        data = json.loads(body)

        total = (
            len(data["waiting"])
            + len(data["active"])
            + len(data["idle"])
            + len(data["completed"])
        )
        assert total == 1  # Only alice's session

    def test_filter_by_status(self, mock_server):
        base_url, _ = mock_server
        _, body = _get(f"{base_url}/api/sessions?days=1&status=waiting")
        data = json.loads(body)

        assert len(data["waiting"]) == 1
        assert len(data["active"]) == 0
        assert len(data["completed"]) == 0

    def test_invalid_days_param(self, mock_server):
        base_url, _ = mock_server
        status, _body = _get(f"{base_url}/api/sessions?days=abc")
        assert status == 200  # Should default to 1, not error


class TestSessionDetailAPI:
    def test_get_detail(self, mock_server):
        base_url, _ = mock_server
        status, body = _get(f"{base_url}/api/session/green-web-a2")
        assert status == 200

        data = json.loads(body)
        assert data["name"] == "green-web-a2"
        assert "timeline" in data
        assert len(data["timeline"]) > 0

    def test_nonexistent_session(self, mock_server):
        base_url, _ = mock_server
        status, _ = _get(f"{base_url}/api/session/nonexistent")
        assert status == 404

    def test_invalid_session_name(self, mock_server):
        base_url, _ = mock_server
        status, _ = _get(f"{base_url}/api/session/../etc/passwd")
        assert status == 400


class TestStaticFiles:
    def test_index_page(self, mock_server):
        base_url, _ = mock_server
        status, body = _get(base_url)
        assert status == 200
        assert b"Foreman Dashboard" in body

    def test_css_file(self, mock_server):
        base_url, _ = mock_server
        status, body = _get(f"{base_url}/style.css")
        assert status == 200
        assert b".session-card" in body

    def test_js_file(self, mock_server):
        base_url, _ = mock_server
        status, body = _get(f"{base_url}/app.js")
        assert status == 200
        assert b"fetchSessions" in body

    def test_directory_traversal(self, mock_server):
        base_url, _ = mock_server
        status, _ = _get(f"{base_url}/../../etc/passwd")
        # Should be 403 or 404, not 200
        assert status in (403, 404)


class TestAuthentication:
    def test_no_token_rejected(self, authed_server):
        base_url, _ = authed_server
        status, _ = _get(f"{base_url}/api/sessions?days=1")
        assert status == 401

    def test_bearer_token_accepted(self, authed_server):
        base_url, _ = authed_server
        status, _ = _get(
            f"{base_url}/api/sessions?days=1",
            token="test-secret-token",
        )
        assert status == 200

    def test_wrong_token_rejected(self, authed_server):
        base_url, _ = authed_server
        status, _ = _get(
            f"{base_url}/api/sessions?days=1",
            token="wrong-token",
        )
        assert status == 401

    def test_basic_auth_accepted(self, authed_server):
        import base64

        base_url, _ = authed_server
        creds = base64.b64encode(b"foreman:test-secret-token").decode()
        req = Request(f"{base_url}/api/sessions?days=1")
        req.add_header("Authorization", f"Basic {creds}")
        resp = urlopen(req)
        assert resp.status == 200

    def test_basic_auth_wrong_password_rejected(self, authed_server):
        import base64
        from urllib.error import HTTPError

        base_url, _ = authed_server
        creds = base64.b64encode(b"foreman:wrong-password").decode()
        req = Request(f"{base_url}/api/sessions?days=1")
        req.add_header("Authorization", f"Basic {creds}")
        with pytest.raises(HTTPError) as exc_info:
            urlopen(req)
        assert exc_info.value.code == 401

    def test_401_includes_www_authenticate(self, authed_server):
        from urllib.error import HTTPError

        base_url, _ = authed_server
        req = Request(f"{base_url}/api/sessions?days=1")
        with pytest.raises(HTTPError) as exc_info:
            urlopen(req)
        assert exc_info.value.code == 401
        assert "Basic" in exc_info.value.headers.get("WWW-Authenticate", "")
