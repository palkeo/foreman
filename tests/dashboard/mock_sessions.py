"""Generate mock JSONL session logs for testing the dashboard.

Can be run as a script to create a test fixture directory:
    python -m tests.dashboard.mock_sessions /tmp/test-logs

Or imported to create fixtures programmatically in tests.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path


def _ts(dt: datetime) -> str:
    return dt.isoformat()


def _llm_call(dt: datetime, cost_usd: float) -> dict:
    """Create an llm_api_call event that produces the given cost.

    Uses claude-haiku-4-5-20251001 output tokens ($5/MTok) so any
    dollar amount that is a multiple of $0.000005 yields an integer
    token count.
    """
    output_tokens = int(cost_usd * 1_000_000 / 5)
    return {
        "event": "llm_api_call",
        "ts": _ts(dt),
        "provider": "anthropic",
        "model": "claude-haiku-4-5-20251001",
        "duration_s": 1.0,
        "input_tokens": 0,
        "output_tokens": output_tokens,
    }


def generate_active_session(start: datetime) -> list[dict]:
    """Generate events for an active session (currently running)."""
    events = [
        {
            "event": "session_start",
            "ts": _ts(start),
            "integration_name": "web",
            "key": ["foreman - alice", "feature-request"],
            "template": "red",
            "max_runtime": 3600,
        },
        {
            "event": "user_message",
            "ts": _ts(start + timedelta(seconds=5)),
            "message": {
                "author": "alice",
                "content": "@**Foreman red** Can you add a login page to the app?",
            },
        },
        {
            "event": "thought",
            "ts": _ts(start + timedelta(seconds=8)),
            "content": "I need to create a login page component.",
        },
        {
            "event": "tool_use",
            "ts": _ts(start + timedelta(seconds=10)),
            "name": "Read",
            "input": {"file_path": "/app/src/pages/index.tsx"},
        },
        {
            "event": "tool_result",
            "ts": _ts(start + timedelta(seconds=11)),
            "content": "export default function Home() { return <div>Hello</div> }",
        },
        {
            "event": "tool_use",
            "ts": _ts(start + timedelta(seconds=15)),
            "name": "Write",
            "input": {"file_path": "/app/src/pages/login.tsx"},
        },
        {
            "event": "tool_result",
            "ts": _ts(start + timedelta(seconds=16)),
            "content": "File written successfully.",
        },
        {
            "event": "tool_use",
            "ts": _ts(start + timedelta(seconds=20)),
            "name": "Bash",
            "input": {
                "command": "cd /app && npm run build",
                "description": "Build the app",
            },
        },
    ]
    return events


def generate_waiting_session(start: datetime) -> list[dict]:
    """Generate events for a session waiting for user input."""
    events = [
        {
            "event": "session_start",
            "ts": _ts(start),
            "integration_name": "web",
            "key": ["foreman - bob", "bug-fix"],
            "template": "green",
            "max_runtime": 3600,
        },
        {
            "event": "user_message",
            "ts": _ts(start + timedelta(seconds=5)),
            "message": {
                "author": "bob",
                "content": "@**Foreman green** The tests are failing, can you fix?",
            },
        },
        {
            "event": "tool_use",
            "ts": _ts(start + timedelta(seconds=10)),
            "name": "Bash",
            "input": {
                "command": "pytest tests/",
                "description": "Run tests",
            },
        },
        {
            "event": "tool_result",
            "ts": _ts(start + timedelta(seconds=30)),
            "content": "FAILED tests/test_auth.py::test_login - AssertionError",
        },
        {
            "event": "tool_use",
            "ts": _ts(start + timedelta(seconds=35)),
            "name": "Grep",
            "input": {"pattern": "test_login", "path": "tests/"},
        },
        {
            "event": "tool_result",
            "ts": _ts(start + timedelta(seconds=36)),
            "content": "tests/test_auth.py:42: def test_login():",
        },
        _llm_call(start + timedelta(minutes=1), 0.42),
        {
            "event": "agent_message",
            "ts": _ts(start + timedelta(minutes=2)),
            "type": "final_message",
            "message": (
                "I found the issue! The test expects a 200 status but the "
                "endpoint now returns 201. Should I update the test to match "
                "the new behavior, or revert the endpoint change?"
            ),
            "num_turns": 3,
        },
    ]
    return events


def generate_completed_session(start: datetime) -> list[dict]:
    """Generate events for a completed session."""
    events = [
        {
            "event": "session_start",
            "ts": _ts(start),
            "integration_name": "web",
            "key": ["foreman - charlie", "refactor"],
            "template": "red",
            "max_runtime": 3600,
        },
        {
            "event": "user_message",
            "ts": _ts(start + timedelta(seconds=5)),
            "message": {
                "author": "charlie",
                "content": "@**Foreman red** Please refactor the database module",
            },
        },
        {
            "event": "tool_use",
            "ts": _ts(start + timedelta(seconds=10)),
            "name": "Read",
            "input": {"file_path": "/app/src/db.py"},
        },
        {
            "event": "tool_result",
            "ts": _ts(start + timedelta(seconds=11)),
            "content": "class Database: ...",
        },
        {
            "event": "tool_use",
            "ts": _ts(start + timedelta(seconds=20)),
            "name": "Edit",
            "input": {
                "file_path": "/app/src/db.py",
                "old_string": "class Database:",
                "new_string": "class DatabaseClient:",
            },
        },
        {
            "event": "tool_result",
            "ts": _ts(start + timedelta(seconds=21)),
            "content": "File edited.",
        },
        {
            "event": "tool_use",
            "ts": _ts(start + timedelta(seconds=30)),
            "name": "Bash",
            "input": {
                "command": "git add -A && git commit -m 'Refactor db module'",
                "description": "Commit changes",
            },
        },
        {
            "event": "tool_result",
            "ts": _ts(start + timedelta(seconds=35)),
            "content": "[main abc1234] Refactor db module",
        },
        _llm_call(start + timedelta(minutes=4), 1.23),
        {
            "event": "agent_message",
            "ts": _ts(start + timedelta(minutes=5)),
            "type": "final_message",
            "message": "Done! Refactored the database module.",
            "num_turns": 5,
        },
        {
            "event": "session_end",
            "ts": _ts(start + timedelta(minutes=5, seconds=10)),
            "reason": "done",
        },
    ]
    return events


def generate_mr_session(start: datetime) -> list[dict]:
    """Generate events for a session with merge request links."""
    events = [
        {
            "event": "session_start",
            "ts": _ts(start),
            "integration_name": "web",
            "key": ["myorg/myproject", "feature-branch"],
            "template": "green",
            "max_runtime": 3600,
        },
        {
            "event": "user_message",
            "ts": _ts(start + timedelta(seconds=5)),
            "message": {
                "author": "dave",
                "content": "Implement the new API endpoint",
            },
        },
        {
            "event": "tool_use",
            "ts": _ts(start + timedelta(seconds=10)),
            "name": "Bash",
            "input": {
                "command": "git push -u origin feature-branch"
                " && echo 'Create MR from the web UI'",
                "description": "Create merge request",
            },
        },
        {
            "event": "tool_result",
            "ts": _ts(start + timedelta(seconds=15)),
            "content": (
                "Created MR: https://git.example.com/myorg/myproject/-/merge_requests/42"
            ),
        },
        _llm_call(start + timedelta(minutes=2), 2.50),
        {
            "event": "agent_message",
            "ts": _ts(start + timedelta(minutes=3)),
            "type": "final_message",
            "message": (
                "MR created: https://git.example.com/myorg/myproject/-/merge_requests/42"
            ),
            "num_turns": 4,
        },
        {
            "event": "session_end",
            "ts": _ts(start + timedelta(minutes=3, seconds=5)),
            "reason": "done",
        },
    ]
    return events


def generate_error_session(start: datetime) -> list[dict]:
    """Generate events for a session that crashed."""
    events = [
        {
            "event": "session_start",
            "ts": _ts(start),
            "integration_name": "web",
            "key": ["foreman - eve", "debugging"],
            "template": "red",
            "max_runtime": 3600,
        },
        {
            "event": "user_message",
            "ts": _ts(start + timedelta(seconds=5)),
            "message": {
                "author": "eve",
                "content": "@**Foreman red** Help me debug this crash",
            },
        },
        {
            "event": "phonehome_logs",
            "ts": _ts(start + timedelta(minutes=1)),
            "reason": "crash",
        },
    ]
    return events


def generate_timeout_session(start: datetime) -> list[dict]:
    """Generate events for a session that timed out."""
    events = [
        {
            "event": "session_start",
            "ts": _ts(start),
            "integration_name": "web",
            "key": ["foreman - frank", "long-task"],
            "template": "red",
            "max_runtime": 1200,
        },
        {
            "event": "user_message",
            "ts": _ts(start + timedelta(seconds=5)),
            "message": {
                "author": "frank",
                "content": "@**Foreman red** Please do a large refactor",
            },
        },
        {
            "event": "tool_use",
            "ts": _ts(start + timedelta(seconds=10)),
            "name": "Read",
            "input": {"file_path": "/app/src/main.py"},
        },
        {
            "event": "tool_result",
            "ts": _ts(start + timedelta(seconds=11)),
            "content": "def main(): pass",
        },
        _llm_call(start + timedelta(minutes=14), 0.85),
        {
            "event": "agent_message",
            "ts": _ts(start + timedelta(minutes=15)),
            "type": "final_message",
            "message": "Working on the refactor...",
            "num_turns": 3,
        },
        {
            "event": "timeout",
            "ts": _ts(start + timedelta(minutes=20)),
            "reason": "timeout",
        },
    ]
    return events


def generate_idle_session(start: datetime) -> list[dict]:
    """Generate events for an idle session (last response was NO_RESPONSE)."""
    events = [
        {
            "event": "session_start",
            "ts": _ts(start),
            "integration_name": "web",
            "key": ["foreman - dave", "general"],
            "template": "red",
            "max_runtime": 3600,
        },
        {
            "event": "user_message",
            "ts": _ts(start + timedelta(seconds=5)),
            "message": {
                "author": "dave",
                "content": "@**Foreman red** Can you check the logs?",
            },
        },
        {
            "event": "tool_use",
            "ts": _ts(start + timedelta(seconds=10)),
            "name": "Bash",
            "input": {
                "command": "tail -20 /var/log/app.log",
                "description": "Check recent logs",
            },
        },
        {
            "event": "tool_result",
            "ts": _ts(start + timedelta(seconds=12)),
            "content": "INFO: All systems nominal",
        },
        _llm_call(start + timedelta(seconds=14), 0.15),
        {
            "event": "agent_message",
            "ts": _ts(start + timedelta(seconds=15)),
            "type": "final_message",
            "message": "Logs look clean — no errors.",
            "num_turns": 1,
        },
        {
            "event": "user_message",
            "ts": _ts(start + timedelta(minutes=5)),
            "message": {
                "author": "eve",
                "content": "thanks dave, I'll take it from here",
            },
        },
        _llm_call(start + timedelta(minutes=5, seconds=2), 0.01),
        {
            "event": "agent_message",
            "ts": _ts(start + timedelta(minutes=5, seconds=3)),
            "type": "final_message",
            "message": "NO_RESPONSE",
            "num_turns": 2,
        },
    ]
    return events


def create_mock_logs(base_dir: Path, now: datetime | None = None) -> Path:
    """Create a set of mock session logs under base_dir.

    Returns the logs directory path.
    """
    if now is None:
        now = datetime.now(UTC)

    day_dir = base_dir / f"{now.year:04d}" / f"{now.month:02d}" / f"{now.day:02d}"
    day_dir.mkdir(parents=True, exist_ok=True)

    sessions = {
        "red-web-a1": generate_active_session(now - timedelta(minutes=10)),
        "green-web-a2": generate_waiting_session(now - timedelta(minutes=30)),
        "red-web-a3": generate_completed_session(now - timedelta(hours=2)),
        "green-cron-a4": generate_mr_session(now - timedelta(hours=1)),
        "red-web-a5": generate_error_session(now - timedelta(hours=3)),
        "red-web-a6": generate_idle_session(now - timedelta(minutes=20)),
        "red-web-a7": generate_timeout_session(now - timedelta(hours=1, minutes=30)),
    }

    for name, events in sessions.items():
        log_file = day_dir / f"{name}.jsonl"
        with open(log_file, "w") as f:
            for event in events:
                f.write(json.dumps(event) + "\n")

    return base_dir


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python -m tests.dashboard.mock_sessions <output-dir>")
        sys.exit(1)

    output = Path(sys.argv[1])
    create_mock_logs(output)
    print(f"Mock session logs written to {output}")
