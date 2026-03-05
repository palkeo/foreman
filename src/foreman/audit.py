"""Audit logging: JSONL session logs to ~/.local/share/foreman/logs."""

from __future__ import annotations

import json
import logging
import re
import threading
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

LOG_ROOT = Path("~/.local/share/foreman/logs").expanduser()

_COUNTER_RE = re.compile(r"^.+-([0-9a-f]+)\.jsonl$")


def _truncate(v):
    s = repr(v)
    return s[:1000] + "..." if len(s) > 1000 else s


class SessionLog:
    """Append-only JSONL log for a single session."""

    def __init__(self, session_name: str, log_root: Path = LOG_ROOT) -> None:
        self.session_name = session_name
        now = datetime.now(tz=UTC)
        day_dir = log_root / now.strftime("%Y/%m/%d")
        day_dir.mkdir(parents=True, exist_ok=True)
        self.path = day_dir / f"{session_name}.jsonl"
        self._file = open(self.path, "a")  # noqa: SIM115
        self._lock = threading.Lock()

    def log(self, event: str, **fields) -> None:
        fields_str = " ".join(f"{k}={_truncate(v)}" for k, v in fields.items())
        logger.info("[%s] event=%r %s", self.session_name, event, fields_str)

        record = {
            "ts": datetime.now(tz=UTC).isoformat(),
            "event": event,
            **fields,
        }
        line = json.dumps(record, default=str) + "\n"
        with self._lock:
            if self._file.closed:
                logger.warning(
                    "[%s] audit log closed, dropping event=%r", self.session_name, event
                )
                return
            self._file.write(line)
            self._file.flush()

    def close(self) -> None:
        with self._lock:
            self._file.flush()
            self._file.close()


def _max_counter_in_dir(day_dir: Path) -> int:
    """Return the highest hex counter found in session logs in *day_dir*, or 0."""
    max_counter = 0
    for p in day_dir.glob("*.jsonl"):
        m = _COUNTER_RE.match(p.name)
        if m:
            max_counter = max(max_counter, int(m.group(1), 16))
    return max_counter


def recover_session_counter(log_root: Path = LOG_ROOT) -> int:
    """Scan log dirs for the highest hex counter, return next value.

    Walks YYYY/MM/DD directories in reverse chronological order and returns
    max_counter + 1 from the most recent day that had sessions.
    """
    if not log_root.is_dir():
        return 1

    for year_dir in sorted(log_root.iterdir(), reverse=True):
        if not year_dir.is_dir() or not year_dir.name.isdigit():
            continue
        for month_dir in sorted(year_dir.iterdir(), reverse=True):
            if not month_dir.is_dir() or not month_dir.name.isdigit():
                continue
            for dd in sorted(month_dir.iterdir(), reverse=True):
                if not dd.is_dir() or not dd.name.isdigit():
                    continue
                mc = _max_counter_in_dir(dd)
                if mc:
                    return mc + 1

    return 1
