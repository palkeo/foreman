#!/usr/bin/env python3
"""Extract the conversation flow from a session log.

Shows user messages, agent responses, and tool usage in a readable timeline.
Omits tool_result content by default to keep output small.

Usage: python3 scripts/extract_conversation.py <session.jsonl>
       python3 scripts/extract_conversation.py <session.jsonl> --with-results
       python3 scripts/extract_conversation.py <session.jsonl> --intermediate-messages
       python3 scripts/extract_conversation.py <session.jsonl> --thoughts
       python3 scripts/extract_conversation.py <session.jsonl> --after 2026-02-15T22:30:00
       python3 scripts/extract_conversation.py <session.jsonl> --before 2026-02-15T23:00:00
"""
import json
import sys
from datetime import datetime


def _parse_ts(raw: str) -> datetime | None:
    """Parse an ISO timestamp string, returning None on failure."""
    try:
        return datetime.fromisoformat(raw[:19])
    except (ValueError, TypeError):
        return None


def extract(
    path: str,
    with_results: bool = False,
    with_intermediate: bool = False,
    with_thoughts: bool = False,
    after: datetime | None = None,
    before: datetime | None = None,
) -> None:
    for line in open(path):
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue

        ev = e.get("event")
        ts = e.get("ts", "")[:19]

        # Apply timestamp filters
        if after or before:
            parsed = _parse_ts(ts)
            if parsed:
                if after and parsed < after:
                    continue
                if before and parsed > before:
                    continue

        if ev == "session_start":
            print(f"[{ts}] === SESSION START: {e.get('name', '')} (template: {e.get('template', '')}) ===")

        elif ev == "user_message":
            msg = e.get("message", {})
            author = msg.get("author", "?")
            content = msg.get("content", "")[:500]
            print(f"\n[{ts}] USER ({author}): {content}")

        elif ev == "thought" and with_thoughts:
            # MITM-ed thoughts from the LLM capability (direct API path)
            text = e.get("text", "")[:300]
            print(f"[{ts}] THOUGHT: {text}")

        elif ev == "tool_use":
            tool = e.get("name", "?")
            inp = e.get("input", {})
            # Show compact representation of tool input
            if tool == "Bash":
                detail = inp.get("command", "")[:200]
            elif tool == "Read":
                detail = inp.get("file_path", "")
            elif tool == "Write":
                detail = f"{inp.get('file_path', '')} ({len(inp.get('content', ''))} chars)"
            elif tool == "Edit":
                detail = inp.get("file_path", "")
            elif tool == "Grep":
                detail = f"pattern={inp.get('pattern', '')[:80]} path={inp.get('path', '')}"
            elif tool == "Glob":
                detail = f"pattern={inp.get('pattern', '')} path={inp.get('path', '')}"
            elif tool == "Task":
                detail = f"[{inp.get('subagent_type', '')}] {inp.get('description', '')[:100]}"
            elif tool == "WebFetch":
                detail = inp.get("url", "")[:150]
            else:
                detail = json.dumps(inp)[:200]
            print(f"[{ts}]   TOOL {tool}: {detail}")

        elif ev == "tool_result" and with_results:
            content = e.get("content", "")[:300]
            is_err = e.get("is_error", False)
            prefix = "ERROR" if is_err else "RESULT"
            print(f"[{ts}]   {prefix}: {content}")

        elif ev == "tool_result" and e.get("is_error"):
            content = e.get("content", "")[:200]
            print(f"[{ts}]   TOOL ERROR: {content}")

        elif ev == "agent_message":
            msg_type = e.get("type", "final_message")
            if msg_type == "intermediate_message" and not with_intermediate:
                continue
            cost = e.get("total_cost_usd", 0)
            msg = e.get("message", "")[:500]
            print(f"\n[{ts}] AGENT ({msg_type}, cumul_cost=${cost:.4f}): {msg}")

        elif ev == "session_end":
            reason = e.get("reason", "?")
            print(f"\n[{ts}] === SESSION END: {reason} ===")

        elif ev == "timeout_warning":
            print(f"[{ts}] ⚠ TIMEOUT WARNING: {e.get('threshold', '')}, {e.get('remaining', '')}s remaining")

        elif ev == "timeout":
            print(f"[{ts}] ⏰ SESSION TIMED OUT")

        elif ev == "context_compaction":
            print(f"[{ts}] ⚠ CONTEXT COMPACTION — agent may be confused")

        elif ev == "agent_end_session":
            print(f"[{ts}] 🛑 AGENT ENDED SESSION")

        elif ev == "phonehome_logs":
            # phonehome_logs is only present when the session ended abnormally
            logs = e.get("logs", "")
            log_lines = [l for l in logs.split("\n") if l.strip()]
            tail = log_lines[-10:]
            print(f"\n[{ts}] ⚠ SYSTEM LOGS (abnormal session end):")
            for log_line in tail:
                print(f"    {log_line}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(
            "Usage: extract_conversation.py <file.jsonl>"
            " [--with-results] [--intermediate-messages]"
            " [--thoughts]"
            " [--after TIMESTAMP] [--before TIMESTAMP]"
        )
        sys.exit(1)

    path = sys.argv[1]
    with_results = "--with-results" in sys.argv
    with_intermediate = "--intermediate-messages" in sys.argv
    with_thoughts = "--thoughts" in sys.argv

    after = None
    before = None
    if "--after" in sys.argv:
        idx = sys.argv.index("--after")
        after = datetime.fromisoformat(sys.argv[idx + 1])
    if "--before" in sys.argv:
        idx = sys.argv.index("--before")
        before = datetime.fromisoformat(sys.argv[idx + 1])

    extract(
        path,
        with_results=with_results,
        with_intermediate=with_intermediate,
        with_thoughts=with_thoughts,
        after=after,
        before=before,
    )
