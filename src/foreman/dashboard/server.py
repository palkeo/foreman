"""Lightweight HTTP server for the Foreman Dashboard.

Serves the static frontend and a JSON API backed by session log parsing.
No external dependencies — stdlib only.
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
import mimetypes
import re
import sys
import tomllib
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from foreman.dashboard.log_parser import (
    discover_sessions,
    find_session_log,
    parse_session_detail,
)

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

# Default log locations to search:
# - ~/foreman-logs: for testing by running the dashboard inside
#   a foreman session with log access
# - ~/.local/share/foreman/logs: for running on the host machine
LOG_SEARCH_PATHS = [
    Path.home() / "foreman-logs",
    Path.home() / ".local" / "share" / "foreman" / "logs",
]

CONFIG_PATH = Path.home() / ".config" / "foreman" / "dashboard.toml"


def _find_logs_dir() -> Path | None:
    """Auto-detect the foreman logs directory."""
    for path in LOG_SEARCH_PATHS:
        if path.is_dir():
            return path
    return None


def _load_config() -> dict:
    """Load dashboard config from ~/.config/foreman/dashboard.toml.

    Returns a dict with optional keys: token, host, port, logs_dir.
    """
    if not CONFIG_PATH.is_file():
        return {}

    try:
        with open(CONFIG_PATH, "rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


class DashboardHandler(BaseHTTPRequestHandler):
    """Handle HTTP requests for the dashboard."""

    logs_dir: Path
    auth_token: str | None = None

    def log_message(self, format, *args):
        """Only log errors, not every request."""
        # args[1] is the status code string for standard log_message
        if args and len(args) >= 2:
            try:
                status = int(args[1])
                if status >= 400:
                    logger.warning(format, *args)
            except ValueError:
                pass

    def _check_auth(self) -> bool:
        """Check authentication. Supports Basic Auth and Bearer token.

        Basic Auth: any username, password must match the configured token.
        Bearer: Authorization header with the token.
        Returns True if OK.
        """
        if not self.auth_token:
            return True  # No auth configured

        auth_header = self.headers.get("Authorization", "")

        # Basic Auth (browser-native login prompt)
        if auth_header.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth_header[6:]).decode()
                # Format is "username:password" — we only check the password
                _, _, password = decoded.partition(":")
                if password and hmac.compare_digest(password, self.auth_token):
                    return True
            except (ValueError, UnicodeDecodeError):
                pass

        # Bearer token (for programmatic API access)
        if auth_header.startswith("Bearer "):
            provided = auth_header[7:]
            if hmac.compare_digest(provided, self.auth_token):
                return True

        # Send 401 with WWW-Authenticate to trigger browser login prompt
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Foreman Dashboard"')
        self.send_header("Content-Type", "text/plain")
        body = b"Unauthorized"
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return False

    def _send_json(self, data, status=200):
        body = json.dumps(data, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, file_path: Path):
        if not file_path.is_file():
            self.send_error(404, "Not found")
            return

        content_type, _ = mimetypes.guess_type(str(file_path))
        if content_type is None:
            content_type = "application/octet-stream"

        body = file_path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._check_auth():
            return

        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        query = parse_qs(parsed.query)

        # API routes
        if path == "/api/sessions":
            self._handle_sessions_api(query)
            return

        if path.startswith("/api/session/"):
            session_name = path[len("/api/session/") :]
            self._handle_session_detail(session_name)
            return

        # Static file serving
        if path in ("", "/"):
            self._send_file(STATIC_DIR / "index.html")
            return

        # Client-side routing: /session/<name> serves the same SPA
        if path.startswith("/session/"):
            self._send_file(STATIC_DIR / "index.html")
            return

        # Serve static files (prevent directory traversal)
        safe_path = path.lstrip("/")
        file_path = (STATIC_DIR / safe_path).resolve()
        if file_path.is_relative_to(STATIC_DIR):
            self._send_file(file_path)
        else:
            self.send_error(403, "Forbidden")

    def _handle_session_detail(self, session_name: str):
        """GET /api/session/<name> — return detailed session info."""
        # Validate session name (alphanumeric, hyphens, underscores only)
        if not re.match(r"^[\w-]+$", session_name):
            self.send_error(400, "Invalid session name")
            return

        log_path = find_session_log(self.logs_dir, session_name)
        if log_path is None:
            self.send_error(404, "Session not found")
            return

        detail = parse_session_detail(log_path)
        self._send_json(detail)

    def _handle_sessions_api(self, query: dict):
        """GET /api/sessions — return all sessions as JSON."""
        try:
            days = int(query.get("days", ["1"])[0])
        except (ValueError, IndexError):
            days = 1

        user_filter = query.get("user", [None])[0]
        status_filter = query.get("status", [None])[0]

        sessions = discover_sessions(self.logs_dir, days=min(days, 30))

        # Apply filters
        if user_filter:
            sessions = [s for s in sessions if s.user == user_filter]
        if status_filter and status_filter != "all":
            sessions = [s for s in sessions if s.status == status_filter]

        # Separate into groups
        waiting = [s for s in sessions if s.status == "waiting"]
        active = [s for s in sessions if s.status == "active"]
        idle = [s for s in sessions if s.status == "idle"]
        completed = [
            s for s in sessions if s.status in ("completed", "error", "timeout")
        ]

        # Sort active/idle/waiting chronologically by creation time
        waiting.sort(key=lambda s: s.started_at or "")
        active.sort(key=lambda s: s.started_at or "")
        idle.sort(key=lambda s: s.started_at or "")
        # Sort completed sessions reverse-chronologically by end time
        completed.sort(key=lambda s: s.last_event_ts or "", reverse=True)

        # Collect unique users
        users = sorted({s.user for s in sessions if s.user})

        # Calculate total cost
        total_cost = sum(s.total_cost_usd for s in sessions)

        self._send_json(
            {
                "waiting": [s.to_dict() for s in waiting],
                "active": [s.to_dict() for s in active],
                "idle": [s.to_dict() for s in idle],
                "completed": [s.to_dict() for s in completed],
                "users": users,
                "stats": {
                    "active_count": len(active),
                    "waiting_count": len(waiting),
                    "idle_count": len(idle),
                    "completed_count": len(completed),
                    "total_cost_usd": round(total_cost, 2),
                },
            }
        )


def run_server(
    host: str | None = None,
    port: int | None = None,
    logs_dir: str | None = None,
    auth_token: str | None = None,
):
    """Start the dashboard HTTP server."""
    # Load config file (CLI args override config)
    config = _load_config()

    if not host:
        host = config.get("host", "127.0.0.1")
    if not port:
        port = int(config.get("port", 8099))
    if not logs_dir:
        logs_dir = config.get("logs_dir") or None
    resolved_logs = Path(logs_dir) if logs_dir else _find_logs_dir()

    if not auth_token:
        auth_token = config.get("token")

    if resolved_logs is None or not resolved_logs.is_dir():
        print("Error: Could not find foreman logs directory.", file=sys.stderr)
        print(
            f"Searched: {', '.join(str(p) for p in LOG_SEARCH_PATHS)}",
            file=sys.stderr,
        )
        print("Use --logs-dir to specify the path.", file=sys.stderr)
        sys.exit(1)

    print("📊 Foreman Dashboard")
    print(f"   Logs:  {resolved_logs}")
    if auth_token:
        masked = auth_token[:4] + "..." if len(auth_token) > 4 else "***"
        print(f"   Auth:  Basic Auth ({masked})")
    else:
        print("   Auth:  none (use config to enable)")
    print(f"   URL:   http://{host}:{port}")
    print()

    DashboardHandler.logs_dir = resolved_logs
    DashboardHandler.auth_token = auth_token
    server = HTTPServer((host, port), DashboardHandler)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        server.shutdown()
