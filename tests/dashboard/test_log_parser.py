"""Tests for the dashboard log parser."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from foreman.dashboard.log_parser import (
    discover_sessions,
    find_session_log,
    parse_session_detail,
    parse_session_log,
)

from .mock_sessions import create_mock_logs


@pytest.fixture
def mock_logs(tmp_path):
    """Create mock session logs and return the base directory."""
    now = datetime(2026, 2, 25, 12, 0, 0, tzinfo=UTC)
    return create_mock_logs(tmp_path, now=now), now


class TestParseSessionLog:
    def test_active_session(self, mock_logs):
        logs_dir, _now = mock_logs
        log_file = logs_dir / "2026" / "02" / "25" / "red-web-a1.jsonl"
        session = parse_session_log(log_file)

        assert session.name == "red-web-a1"
        assert session.status == "active"
        assert session.user == "alice"
        assert len(session.recent_tools) > 0
        assert session.recent_tools[-1].is_current is True

    def test_waiting_session(self, mock_logs):
        logs_dir, _now = mock_logs
        log_file = logs_dir / "2026" / "02" / "25" / "green-web-a2.jsonl"
        session = parse_session_log(log_file)

        assert session.name == "green-web-a2"
        assert session.status == "waiting"
        assert session.user == "bob"
        assert session.last_agent_message != ""
        assert "200" in session.last_agent_message
        assert abs(session.total_cost_usd - 0.42) < 0.001

    def test_completed_session(self, mock_logs):
        logs_dir, _now = mock_logs
        log_file = logs_dir / "2026" / "02" / "25" / "red-web-a3.jsonl"
        session = parse_session_log(log_file)

        assert session.name == "red-web-a3"
        assert session.status == "completed"
        assert session.user == "charlie"
        assert session.end_reason == "done"
        assert abs(session.total_cost_usd - 1.23) < 0.001

    def test_idle_session(self, mock_logs):
        logs_dir, _now = mock_logs
        log_file = logs_dir / "2026" / "02" / "25" / "red-web-a6.jsonl"
        session = parse_session_log(log_file)

        assert session.name == "red-web-a6"
        assert session.status == "idle"
        assert abs(session.total_cost_usd - 0.16) < 0.001

    def test_error_session(self, mock_logs):
        logs_dir, _now = mock_logs
        log_file = logs_dir / "2026" / "02" / "25" / "red-web-a5.jsonl"
        session = parse_session_log(log_file)

        assert session.name == "red-web-a5"
        assert session.status == "error"
        assert session.end_reason == "crash"

    def test_timeout_session(self, mock_logs):
        logs_dir, _now = mock_logs
        log_file = logs_dir / "2026" / "02" / "25" / "red-web-a7.jsonl"
        session = parse_session_log(log_file)

        assert session.name == "red-web-a7"
        assert session.status == "timeout"
        assert session.end_reason == "timeout"
        assert abs(session.total_cost_usd - 0.85) < 0.001

    def test_mr_extraction(self, mock_logs):
        logs_dir, _now = mock_logs
        log_file = logs_dir / "2026" / "02" / "25" / "green-cron-a4.jsonl"
        session = parse_session_log(log_file)

        assert len(session.merge_requests) == 1
        assert session.merge_requests[0].project == "myorg/myproject"
        assert session.merge_requests[0].iid == 42

    def test_mr_extraction_ignores_tool_results(self, tmp_path):
        """MRs mentioned only in tool_result events (e.g. git log)
        should NOT be shown — only chat-visible messages count."""
        start = datetime(2026, 2, 25, 12, 0, 0, tzinfo=UTC)
        events = [
            {
                "event": "session_start",
                "ts": start.isoformat(),
                "integration_name": "web",
                "key": ["foreman - test", "topic"],
                "template": "red",
                "max_runtime": 3600,
            },
            {
                "event": "user_message",
                "ts": (start + timedelta(seconds=5)).isoformat(),
                "message": {
                    "author": "tester",
                    "content": "Check out the open MRs",
                },
            },
            # tool_result referencing an old MR — should be ignored
            {
                "event": "tool_result",
                "ts": (start + timedelta(seconds=10)).isoformat(),
                "content": (
                    "!10 https://git.example.com/myorg/old-project/-/merge_requests/10\n"
                    "!11 https://git.example.com/myorg/old-project/-/merge_requests/11"
                ),
            },
            # intermediate agent_message — not shown in chat, should be ignored
            {
                "event": "agent_message",
                "ts": (start + timedelta(seconds=12)).isoformat(),
                "type": "intermediate_message",
                "message": (
                    "I see https://git.example.com/myorg/old-project/-/merge_requests/10"
                ),
            },
            # final agent_message mentioning only one MR — this IS chat-visible
            {
                "event": "agent_message",
                "ts": (start + timedelta(seconds=15)).isoformat(),
                "type": "final_message",
                "message": (
                    "Created https://git.example.com/myorg/myproject/-/merge_requests/99"
                ),
                "num_turns": 1,
            },
        ]

        log_file = tmp_path / "test-mr-filter.jsonl"
        with open(log_file, "w") as f:
            for event in events:
                f.write(json.dumps(event) + "\n")

        session = parse_session_log(log_file)

        # Should only have the MR from the final agent message
        assert len(session.merge_requests) == 1
        assert session.merge_requests[0].project == "myorg/myproject"
        assert session.merge_requests[0].iid == 99

    def test_mr_extraction_from_user_message(self, tmp_path):
        """MRs mentioned in user messages should be extracted."""
        start = datetime(2026, 2, 25, 12, 0, 0, tzinfo=UTC)
        events = [
            {
                "event": "session_start",
                "ts": start.isoformat(),
                "integration_name": "web",
                "key": ["foreman - test", "topic"],
                "template": "red",
                "max_runtime": 3600,
            },
            {
                "event": "user_message",
                "ts": (start + timedelta(seconds=5)).isoformat(),
                "message": {
                    "author": "tester",
                    "content": (
                        "Please review "
                        "https://git.example.com/myorg/proj/-/merge_requests/7"
                    ),
                },
            },
        ]

        log_file = tmp_path / "test-mr-user.jsonl"
        with open(log_file, "w") as f:
            for event in events:
                f.write(json.dumps(event) + "\n")

        session = parse_session_log(log_file)
        assert len(session.merge_requests) == 1
        assert session.merge_requests[0].project == "myorg/proj"
        assert session.merge_requests[0].iid == 7

    def test_api_message_treated_as_visible(self, tmp_path):
        """agent_message with type=api_message (from POST /session/message)
        should be treated as user-visible: affects status, last_agent_message,
        MR extraction, and timeline."""
        start = datetime(2026, 2, 25, 12, 0, 0, tzinfo=UTC)
        events = [
            {
                "event": "session_start",
                "ts": start.isoformat(),
                "integration_name": "signal",
                "key": ["foreman - test", "topic"],
                "template": "red",
                "max_runtime": 3600,
            },
            {
                "event": "user_message",
                "ts": (start + timedelta(seconds=5)).isoformat(),
                "message": {"author": "tester", "content": "Do something"},
            },
            {
                "event": "tool_use",
                "ts": (start + timedelta(seconds=10)).isoformat(),
                "name": "Bash",
                "input": {"command": "echo working"},
            },
            # Agent sends a mid-turn acknowledgement via the session API
            {
                "event": "agent_message",
                "ts": (start + timedelta(seconds=12)).isoformat(),
                "type": "api_message",
                "message": "On it \u2014 working on this now.",
            },
            # More tool calls follow (session is still active)
            {
                "event": "tool_use",
                "ts": (start + timedelta(seconds=15)).isoformat(),
                "name": "Bash",
                "input": {"command": "echo done"},
            },
            # Then a final_message wraps up
            {
                "event": "agent_message",
                "ts": (start + timedelta(seconds=20)).isoformat(),
                "type": "final_message",
                "message": "All done! Created https://git.example.com/myorg/proj/-/merge_requests/55",
                "num_turns": 1,
            },
        ]

        log_file = tmp_path / "test-api-msg.jsonl"
        with open(log_file, "w") as f:
            for event in events:
                f.write(json.dumps(event) + "\n")

        session = parse_session_log(log_file)
        assert session.status == "waiting"
        assert "All done" in session.last_agent_message
        # MR from final_message should be extracted
        assert len(session.merge_requests) == 1
        assert session.merge_requests[0].iid == 55

        # Timeline should include both the api_message and final_message as "agent"
        detail = parse_session_detail(log_file)
        agent_entries = [t for t in detail["timeline"] if t["kind"] == "agent"]
        assert len(agent_entries) == 2
        assert "On it" in agent_entries[0]["content"]
        assert "All done" in agent_entries[1]["content"]

    def test_api_message_only_session_status(self, tmp_path):
        """A session whose last user-visible message is an api_message
        (no final_message after it) should be detected as 'waiting'."""
        start = datetime(2026, 2, 25, 12, 0, 0, tzinfo=UTC)
        events = [
            {
                "event": "session_start",
                "ts": start.isoformat(),
                "integration_name": "signal",
                "key": ["foreman - test", "topic"],
                "template": "red",
                "max_runtime": 86400,
            },
            {
                "event": "user_message",
                "ts": (start + timedelta(seconds=5)).isoformat(),
                "message": {"author": "tester", "content": "Do something"},
            },
            {
                "event": "agent_message",
                "ts": (start + timedelta(seconds=10)).isoformat(),
                "type": "api_message",
                "message": "Acknowledged \u2014 looking into it.",
            },
        ]

        log_file = tmp_path / "test-api-only.jsonl"
        with open(log_file, "w") as f:
            for event in events:
                f.write(json.dumps(event) + "\n")

        session = parse_session_log(log_file)
        # api_message is user-visible, so session should be "waiting"
        assert session.status == "waiting"
        assert "Acknowledged" in session.last_agent_message

    def test_api_message_mr_extraction(self, tmp_path):
        """MR links in api_message events should be extracted."""
        start = datetime(2026, 2, 25, 12, 0, 0, tzinfo=UTC)
        events = [
            {
                "event": "session_start",
                "ts": start.isoformat(),
                "integration_name": "signal",
                "key": ["foreman - test", "topic"],
                "template": "red",
                "max_runtime": 3600,
            },
            {
                "event": "user_message",
                "ts": (start + timedelta(seconds=5)).isoformat(),
                "message": {"author": "tester", "content": "Create an MR"},
            },
            {
                "event": "agent_message",
                "ts": (start + timedelta(seconds=10)).isoformat(),
                "type": "api_message",
                "message": "MR ready: https://git.example.com/myorg/repo/-/merge_requests/77",
            },
        ]

        log_file = tmp_path / "test-api-mr.jsonl"
        with open(log_file, "w") as f:
            for event in events:
                f.write(json.dumps(event) + "\n")

        session = parse_session_log(log_file)
        assert len(session.merge_requests) == 1
        assert session.merge_requests[0].project == "myorg/repo"
        assert session.merge_requests[0].iid == 77


    def test_to_dict(self, mock_logs):
        logs_dir, _now = mock_logs
        log_file = logs_dir / "2026" / "02" / "25" / "green-web-a2.jsonl"
        session = parse_session_log(log_file)
        d = session.to_dict()

        assert d["name"] == "green-web-a2"
        assert d["status"] == "waiting"
        assert "log_path" not in d  # Should not leak server path
        assert isinstance(d["recent_tools"], list)
        assert isinstance(d["merge_requests"], list)

    def test_waiting_despite_trailing_thought_and_tool_result(self, tmp_path):
        """A session whose last final_message is followed by thought/tool_result
        SDK cleanup events (and possibly http_proxy events) should be classified
        as 'waiting', not 'active'.  Regression test for red-web-12c."""
        start = datetime(2026, 2, 25, 12, 0, 0, tzinfo=UTC)
        events = [
            {
                "event": "session_start",
                "ts": start.isoformat(),
                "integration_name": "web",
                "key": ["foreman - test", "topic"],
                "template": "red",
                "max_runtime": 86400,
            },
            {
                "event": "user_message",
                "ts": (start + timedelta(seconds=5)).isoformat(),
                "message": {"author": "tester", "content": "Do something"},
            },
            {
                "event": "tool_use",
                "ts": (start + timedelta(seconds=10)).isoformat(),
                "name": "Bash",
                "input": {"command": "echo hello"},
            },
            {
                "event": "llm_api_call",
                "ts": (start + timedelta(seconds=14)).isoformat(),
                "provider": "anthropic",
                "model": "claude-haiku-4-5-20251001",
                "duration_s": 1.0,
                "input_tokens": 0,
                "output_tokens": 100000,
            },
            {
                "event": "agent_message",
                "ts": (start + timedelta(seconds=15)).isoformat(),
                "type": "final_message",
                "message": "All done!",
                "num_turns": 1,
            },
            # SDK cleanup events that appear after the final_message
            {
                "event": "tool_result",
                "ts": (start + timedelta(seconds=15, milliseconds=2)).isoformat(),
                "content": "ok",
            },
            {
                "event": "thought",
                "ts": (start + timedelta(seconds=15, milliseconds=3)).isoformat(),
            },
            # Periodic phonehome proxy requests (hours later)
            {
                "event": "http_proxy_connect",
                "ts": (start + timedelta(hours=1)).isoformat(),
            },
            {
                "event": "http_proxy_request",
                "ts": (start + timedelta(hours=1, milliseconds=2)).isoformat(),
            },
        ]

        log_file = tmp_path / "test-sdk-cleanup.jsonl"
        with open(log_file, "w") as f:
            for event in events:
                f.write(json.dumps(event) + "\n")

        session = parse_session_log(log_file)
        assert session.status == "waiting"
        assert session.last_agent_message == "All done!"
        assert abs(session.total_cost_usd - 0.50) < 0.001

    def test_nonexistent_file(self, tmp_path):
        session = parse_session_log(tmp_path / "does-not-exist.jsonl")
        assert session.name == "does-not-exist"
        assert session.status == "active"  # Default

    def test_empty_file(self, tmp_path):
        log_file = tmp_path / "empty.jsonl"
        log_file.write_text("")
        session = parse_session_log(log_file)
        assert session.name == "empty"

    def test_malformed_json(self, tmp_path):
        log_file = tmp_path / "bad.jsonl"
        log_file.write_text("not json\n{bad\n")
        session = parse_session_log(log_file)
        assert session.name == "bad"

    def test_none_message_does_not_crash(self, tmp_path):
        """Regression: event.get('message', '') returns None when key
        exists with None value, causing AttributeError on .strip()."""
        start = datetime(2026, 2, 25, 12, 0, 0, tzinfo=UTC)
        events = [
            {
                "event": "session_start",
                "ts": start.isoformat(),
                "integration_name": "signal",
                "key": ["foreman - test", "topic"],
                "template": "red",
                "max_runtime": 3600,
            },
            {
                "event": "user_message",
                "ts": (start + timedelta(seconds=5)).isoformat(),
                "message": {"author": "tester", "content": "hello"},
            },
            {
                "event": "agent_message",
                "ts": (start + timedelta(seconds=10)).isoformat(),
                "type": "final_message",
                "message": None,
                "num_turns": 1,
            },
        ]

        log_file = tmp_path / "none-msg.jsonl"
        with open(log_file, "w") as f:
            for event in events:
                f.write(json.dumps(event) + "\n")

        session = parse_session_log(log_file)
        assert session.status == "waiting"

        detail = parse_session_detail(log_file)
        assert "timeline" in detail


class TestDiscoverSessions:
    def test_discover(self, mock_logs, monkeypatch):
        logs_dir, _now = mock_logs
        # Monkeypatch datetime.now to return our fixed time
        import foreman.dashboard.log_parser as lp

        monkeypatch.setattr(
            lp,
            "datetime",
            type(
                "FakeDT",
                (),
                {
                    "now": staticmethod(lambda tz=None: _now),
                    "fromisoformat": datetime.fromisoformat,
                },
            ),
        )

        sessions = discover_sessions(logs_dir, days=1)
        assert len(sessions) == 7

        names = {s.name for s in sessions}
        assert "red-web-a1" in names
        assert "green-web-a2" in names
        assert "red-web-a6" in names

    def test_discover_empty_dir(self, tmp_path):
        sessions = discover_sessions(tmp_path, days=1)
        assert sessions == []


class TestFindSessionLog:
    def test_find_existing(self, mock_logs, monkeypatch):
        logs_dir, _now = mock_logs
        import foreman.dashboard.log_parser as lp

        monkeypatch.setattr(
            lp,
            "datetime",
            type(
                "FakeDT",
                (),
                {
                    "now": staticmethod(lambda tz=None: _now),
                    "fromisoformat": datetime.fromisoformat,
                },
            ),
        )

        path = find_session_log(logs_dir, "red-web-a1")
        assert path is not None
        assert path.name == "red-web-a1.jsonl"

    def test_find_nonexistent(self, mock_logs, monkeypatch):
        logs_dir, _now = mock_logs
        import foreman.dashboard.log_parser as lp

        monkeypatch.setattr(
            lp,
            "datetime",
            type(
                "FakeDT",
                (),
                {
                    "now": staticmethod(lambda tz=None: _now),
                    "fromisoformat": datetime.fromisoformat,
                },
            ),
        )

        path = find_session_log(logs_dir, "nonexistent-session")
        assert path is None


class TestParseSessionDetail:
    def test_detail_timeline(self, mock_logs):
        logs_dir, _now = mock_logs
        log_file = logs_dir / "2026" / "02" / "25" / "green-web-a2.jsonl"
        detail = parse_session_detail(log_file)

        assert detail["name"] == "green-web-a2"
        assert "timeline" in detail
        timeline = detail["timeline"]

        # Should have user message, tool calls, and agent message
        kinds = {t["kind"] for t in timeline}
        assert "user" in kinds
        assert "tool" in kinds
        assert "agent" in kinds

        # First entry should be user message
        assert timeline[0]["kind"] == "user"
        assert timeline[0]["author"] == "bob"

        # Agent message should be included
        agent_entries = [t for t in timeline if t["kind"] == "agent"]
        assert len(agent_entries) == 1
        assert "200" in agent_entries[0]["content"]

    def test_detail_strips_mentions(self, mock_logs):
        logs_dir, _now = mock_logs
        log_file = logs_dir / "2026" / "02" / "25" / "green-web-a2.jsonl"
        detail = parse_session_detail(log_file)
        user_entry = detail["timeline"][0]

        # @**Foreman green** should be stripped
        assert "@**" not in user_entry["content"]
        assert "tests are failing" in user_entry["content"]
