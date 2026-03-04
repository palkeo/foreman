"""Session API: HTTP endpoints for session management.

It's very similar to a capability, but lives here because
it's 100% a mandatory core thing.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from typing import Any

from foreman import __commit__, __version__
from foreman.session import Verbosity

logger = logging.getLogger(__name__)


def handle_session_api(handler: Any, method: str, path: str) -> None:
    """Dispatch a /session/* request to the appropriate handler."""
    session = handler._authenticate_bearer()
    if session is None:
        return

    sub_path = path[len("/session/") :]

    if sub_path == "about" and method == "GET":
        _handle_get_about(handler, session)
    elif sub_path == "runtime" and method == "GET":
        _handle_get_runtime(handler, session)
    elif sub_path == "verbosity" and method == "GET":
        _handle_get_verbosity(handler, session)
    elif sub_path == "verbosity" and method == "POST":
        _handle_post_verbosity(handler, session)
    elif sub_path == "shutdown" and method == "POST":
        _handle_post_shutdown(handler, session)
    elif sub_path == "message" and method == "POST":
        _handle_post_message(handler, session)
    else:
        handler._error(404, f"Unknown session endpoint: {method} /session/{sub_path}")


# ---------------------------------------------------------------------------
# Handler functions
# ---------------------------------------------------------------------------


def _handle_get_about(handler: Any, session: Any) -> None:
    now = datetime.now(tz=UTC)
    started_ago = (now - session.created_at).total_seconds()
    remaining = max(0.0, session.deadline - time.monotonic())
    handler._json_response(
        200,
        {
            "version": __version__,
            "commit": __commit__,
            "started_seconds_ago": int(started_ago),
            "remaining_seconds": int(remaining),
            "total_cost_usd": round(session.total_cost_usd, 6),
        },
    )


def _handle_get_runtime(handler: Any, session: Any) -> None:
    now = datetime.now(tz=UTC)
    started_ago = (now - session.created_at).total_seconds()
    remaining = max(0.0, session.deadline - time.monotonic())
    handler._json_response(
        200,
        {
            "started_seconds_ago": int(started_ago),
            "remaining_seconds": int(remaining),
        },
    )


def _handle_get_verbosity(handler: Any, session: Any) -> None:
    handler._json_response(200, {"verbosity": session.verbosity.value})


def _handle_post_verbosity(handler: Any, session: Any) -> None:
    body = handler._read_body()
    if body is None:
        return
    try:
        data = json.loads(body) if body else {}
    except json.JSONDecodeError:
        handler._error(400, "Invalid JSON body")
        return

    raw = data.get("verbosity")
    try:
        verbosity = Verbosity(raw)
    except ValueError:
        valid = [v.value for v in Verbosity]
        handler._error(
            400,
            f"Invalid 'verbosity' field: must be one of {valid}",
        )
        return

    session.verbosity = verbosity
    session.audit_log.log("verbosity", verbosity=verbosity.value, source="session_api")
    handler._json_response(200, {"verbosity": session.verbosity.value})


def _handle_post_shutdown(handler: Any, session: Any) -> None:
    body = handler._read_body()
    if body is None:
        return
    try:
        data = json.loads(body) if body else {}
    except json.JSONDecodeError:
        data = {}

    reason = data.get("reason") or "agent API request"
    session.audit_log.log("agent_shutdown_requested", reason=reason)
    session.request_shutdown(reason)
    handler._json_response(200, {"status": "shutdown_requested"})


def _handle_post_message(handler: Any, session: Any) -> None:
    body = handler._read_body()
    if body is None:
        return
    try:
        data = json.loads(body) if body else {}
    except json.JSONDecodeError:
        handler._error(400, "Invalid JSON body")
        return

    content = data.get("content")
    if not isinstance(content, str) or not content.strip():
        handler._error(400, "Missing or empty 'content' field")
        return

    content = session.rewrite_outgoing(content.strip())
    session.integration.send_reply(session, content)
    session.audit_log.log("agent_message", type="api_message", message=content)
    handler._json_response(200, {"status": "sent"})
