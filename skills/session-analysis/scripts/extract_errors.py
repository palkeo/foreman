#!/usr/bin/env python3
"""Extract all errors and failures from a session log.

Shows tool errors, session errors, and patterns of repeated failures
(retry storms). Useful for identifying what went wrong in a session.

Usage: python3 scripts/extract_errors.py <session.jsonl>
"""
import json
import sys
from datetime import datetime


def extract_errors(path: str) -> None:
    events = []
    for line in open(path):
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue

    errors = []
    # Track consecutive tool errors for retry storm detection
    consecutive_errors = 0
    max_consecutive = 0
    last_tool = None
    retry_storms = []  # (tool_name, count, first_ts)
    storm_tool = None
    storm_count = 0
    storm_start = None

    for i, e in enumerate(events):
        ev = e.get("event")
        ts = e.get("ts", "")[:19]

        if ev == "tool_result" and e.get("is_error"):
            content = e.get("content", "")[:500]
            # Find the preceding tool_use
            tool_name = "unknown"
            for j in range(i - 1, max(i - 5, -1), -1):
                if events[j].get("event") == "tool_use":
                    tool_name = events[j].get("name", "unknown")
                    break

            errors.append({"ts": ts, "tool": tool_name, "content": content})
            consecutive_errors += 1

            if tool_name == storm_tool:
                storm_count += 1
            else:
                if storm_count >= 3:
                    retry_storms.append((storm_tool, storm_count, storm_start))
                storm_tool = tool_name
                storm_count = 1
                storm_start = ts

        elif ev == "tool_result" and not e.get("is_error"):
            if storm_count >= 3:
                retry_storms.append((storm_tool, storm_count, storm_start))
            max_consecutive = max(max_consecutive, consecutive_errors)
            consecutive_errors = 0
            storm_tool = None
            storm_count = 0

        elif ev == "session_end" and e.get("error"):
            errors.append({"ts": ts, "tool": "SESSION", "content": e["error"][:500]})

        elif ev == "channel_error":
            errors.append({"ts": ts, "tool": "CHANNEL", "content": e.get("message", "")[:500]})

        elif ev == "context_compaction":
            errors.append({
                "ts": ts,
                "tool": "COMPACTION",
                "content": "Context window compacted — agent may be confused",
            })

        elif ev == "phonehome_logs":
            # phonehome_logs is only present when the session ended abnormally
            logs = e.get("logs", "")
            log_lines = [l for l in logs.split("\n") if l.strip()]
            tail = log_lines[-10:]
            tail_text = "\n    ".join(tail)
            errors.append({
                "ts": ts,
                "tool": "SYSTEM",
                "content": f"Abnormal session end — system logs (last {len(tail)} lines):\n    {tail_text}",
            })

    # Final storm check
    if storm_count >= 3:
        retry_storms.append((storm_tool, storm_count, storm_start))

    if not errors:
        print("No errors found.")
        return

    print(f"Found {len(errors)} error(s):\n")
    for err in errors:
        print(f"[{err['ts']}] {err['tool']}: {err['content']}")
        print()

    if retry_storms:
        print("=" * 60)
        print("RETRY STORMS DETECTED:")
        for tool, count, start_ts in retry_storms:
            print(f"  {tool}: {count} consecutive errors starting at {start_ts}")
        print()

    print(f"Max consecutive errors: {max_consecutive}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: extract_errors.py <file.jsonl>")
        sys.exit(1)
    extract_errors(sys.argv[1])
