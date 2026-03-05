"""Tests for the audit logging module."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime

from foreman.audit import SessionLog, recover_session_counter


class TestSessionLog:
    def test_creates_file_with_correct_structure(self, tmp_path):
        log = SessionLog("web-1a", log_root=tmp_path)
        log.log("test_event", foo="bar")
        log.close()

        now = datetime.now(tz=UTC)
        expected_dir = tmp_path / now.strftime("%Y/%m/%d")
        assert expected_dir.is_dir()
        assert log.path == expected_dir / "web-1a.jsonl"
        assert log.path.exists()

    def test_writes_valid_jsonl(self, tmp_path):
        log = SessionLog("test-1", log_root=tmp_path)
        log.log("session_start", name="test-1", key=["s", "t"])
        log.log("prompt", prompt="hello world")
        log.close()

        lines = log.path.read_text().strip().split("\n")
        assert len(lines) == 2

        record1 = json.loads(lines[0])
        assert record1["event"] == "session_start"
        assert record1["name"] == "test-1"
        assert record1["key"] == ["s", "t"]
        assert "ts" in record1

        record2 = json.loads(lines[1])
        assert record2["event"] == "prompt"
        assert record2["prompt"] == "hello world"

    def test_ts_is_iso8601(self, tmp_path):
        log = SessionLog("test-ts", log_root=tmp_path)
        log.log("check")
        log.close()

        record = json.loads(log.path.read_text().strip())
        ts = record["ts"]
        # Should parse as ISO 8601
        dt = datetime.fromisoformat(ts)
        assert dt.tzinfo is not None

    def test_thread_safety(self, tmp_path):
        log = SessionLog("threaded-1", log_root=tmp_path)
        errors = []

        def writer(n):
            try:
                for i in range(50):
                    log.log("write", thread=n, i=i)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=writer, args=(t,)) for t in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        log.close()

        assert not errors
        lines = log.path.read_text().strip().split("\n")
        assert len(lines) == 200  # 4 threads * 50 writes
        for line in lines:
            json.loads(line)  # all valid JSON


class TestRecoverSessionCounter:
    def test_empty_dir(self, tmp_path):
        now = datetime.now(tz=UTC)
        day_dir = tmp_path / now.strftime("%Y/%m/%d")
        day_dir.mkdir(parents=True)
        assert recover_session_counter(tmp_path) == 1

    def test_no_dir(self, tmp_path):
        assert recover_session_counter(tmp_path) == 1

    def test_finds_max_hex_counter(self, tmp_path):
        now = datetime.now(tz=UTC)
        day_dir = tmp_path / now.strftime("%Y/%m/%d")
        day_dir.mkdir(parents=True)
        (day_dir / "web-a.jsonl").touch()
        (day_dir / "web-f.jsonl").touch()
        (day_dir / "cron-3.jsonl").touch()
        assert recover_session_counter(tmp_path) == 16  # 0xf + 1

    def test_ignores_non_matching_files(self, tmp_path):
        now = datetime.now(tz=UTC)
        day_dir = tmp_path / now.strftime("%Y/%m/%d")
        day_dir.mkdir(parents=True)
        (day_dir / "random.jsonl").touch()
        (day_dir / "notes.txt").touch()
        (day_dir / "web-5.jsonl").touch()
        assert recover_session_counter(tmp_path) == 6  # 0x5 + 1

    def test_falls_back_to_previous_day(self, tmp_path):
        # No sessions today, but yesterday had some.
        prev_dir = tmp_path / "2025/12/31"
        prev_dir.mkdir(parents=True)
        (prev_dir / "web-a.jsonl").touch()
        (prev_dir / "cron-3.jsonl").touch()
        assert recover_session_counter(tmp_path) == 11  # 0xa + 1

    def test_falls_back_to_most_recent_day(self, tmp_path):
        # Multiple past days — should pick the most recent one.
        old_dir = tmp_path / "2025/11/15"
        old_dir.mkdir(parents=True)
        (old_dir / "web-ff.jsonl").touch()

        recent_dir = tmp_path / "2025/12/20"
        recent_dir.mkdir(parents=True)
        (recent_dir / "web-5.jsonl").touch()

        assert recover_session_counter(tmp_path) == 6  # 0x5 + 1 (from Dec 20)
