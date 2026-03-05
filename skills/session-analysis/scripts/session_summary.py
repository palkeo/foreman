#!/usr/bin/env python3
"""Print a compact summary of a session log file.

Outputs: session name, duration, cost, token counts, turn count,
tool usage breakdown, error count, and user messages (truncated).

Usage: python3 scripts/session_summary.py <path-to-session.jsonl>
       python3 scripts/session_summary.py ~/foreman-logs/2026/02/12/*.jsonl
"""
import json
import sys
from datetime import datetime
from pathlib import Path


def summarize(path: str) -> dict:
    events = []
    for line in open(path):
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue

    if not events:
        return {"file": path, "empty": True}

    name = ""
    total_cost = 0.0
    total_input_tokens = 0
    total_output_tokens = 0
    total_cache_read = 0
    total_cache_create = 0
    final_messages = 0
    intermediate_messages = 0
    tool_counts: dict[str, int] = {}
    tool_errors = 0
    user_messages: list[str] = []
    agent_messages: list[str] = []
    thoughts = 0
    compactions = 0
    session_end_reason = None
    error_text = None
    system_issue = None
    timestamps = []

    for e in events:
        ev = e.get("event")
        ts = e.get("ts")
        if ts:
            timestamps.append(ts)

        if ev == "session_start":
            name = e.get("name", "")
        elif ev == "session_end":
            session_end_reason = e.get("reason")
            if e.get("error"):
                error_text = e["error"][:300]
        elif ev == "user_message":
            msg = e.get("message", {})
            content = msg.get("content", "")[:150]
            user_messages.append(content)
        elif ev == "agent_message":
            total_cost = e.get("total_cost_usd", total_cost)
            usage = e.get("usage", {})
            total_input_tokens += usage.get("input_tokens", 0)
            total_output_tokens += usage.get("output_tokens", 0)
            total_cache_read += usage.get("cache_read_input_tokens", 0)
            total_cache_create += usage.get("cache_creation_input_tokens", 0)
            msg_type = e.get("type", "final_message")
            if msg_type == "intermediate_message":
                intermediate_messages += 1
            else:
                final_messages += 1
            msg = e.get("message", "")[:150]
            agent_messages.append(msg)
        elif ev == "context_compaction":
            compactions += 1
        elif ev == "thought":
            thoughts += 1
        elif ev == "tool_use":
            tool_name = e.get("name", "unknown")
            tool_counts[tool_name] = tool_counts.get(tool_name, 0) + 1
        elif ev == "tool_result":
            if e.get("is_error"):
                tool_errors += 1
        elif ev == "phonehome_logs":
            # phonehome_logs is only present when the session ended abnormally
            logs = e.get("logs", "")
            log_lines = [l for l in logs.split("\n") if l.strip()]
            # Show the last non-empty line as a summary
            if log_lines:
                system_issue = log_lines[-1].strip()[:200]

    duration_str = ""
    if len(timestamps) >= 2:
        try:
            t0 = datetime.fromisoformat(timestamps[0])
            t1 = datetime.fromisoformat(timestamps[-1])
            dur = t1 - t0
            minutes = dur.total_seconds() / 60
            duration_str = f"{minutes:.1f} min"
        except Exception:
            pass

    return {
        "file": Path(path).name,
        "name": name,
        "duration": duration_str,
        "cost_usd": round(total_cost, 4),
        "final_messages": final_messages,
        "intermediate_messages": intermediate_messages,
        "thoughts": thoughts,
        "compactions": compactions,
        "input_tokens": total_input_tokens,
        "output_tokens": total_output_tokens,
        "cache_read_tokens": total_cache_read,
        "cache_create_tokens": total_cache_create,
        "tool_calls": sum(tool_counts.values()),
        "tool_errors": tool_errors,
        "tools": dict(sorted(tool_counts.items(), key=lambda x: -x[1])),
        "end_reason": session_end_reason,
        "error": error_text,
        "system_issue": system_issue,
        "user_messages": user_messages,
    }


def print_summary(s: dict) -> None:
    if s.get("empty"):
        print(f"  {s['file']}: (empty)")
        return
    print(f"  Session: {s['name']} ({s['file']})")
    compaction_str = f"  ⚠ Compactions: {s['compactions']}" if s.get("compactions") else ""
    print(
        f"    Duration: {s['duration']}  |  Cost: ${s['cost_usd']:.4f}"
        f"  |  Turns: {s['final_messages']}"
        f"  Intermediate: {s['intermediate_messages']}"
        f"  Thoughts: {s['thoughts']}"
        f"{compaction_str}"
    )
    print(
        f"    Tokens — in: {s['input_tokens']:,}"
        f"  out: {s['output_tokens']:,}"
        f"  cache_read: {s['cache_read_tokens']:,}"
        f"  cache_create: {s['cache_create_tokens']:,}"
    )
    print(
        f"    Tool calls: {s['tool_calls']}"
        f"  errors: {s['tool_errors']}"
    )
    if s["tools"]:
        tools_str = "  ".join(f"{k}:{v}" for k, v in s["tools"].items())
        print(f"    Tools: {tools_str}")
    print(f"    End: {s['end_reason']}")
    if s.get("error"):
        print(f"    Error: {s['error'][:200]}")
    if s.get("system_issue"):
        print(f"    ⚠ System: {s['system_issue']}")
    if s["user_messages"]:
        for i, msg in enumerate(s["user_messages"][:5]):
            clean = msg.replace("\n", " ")[:120]
            print(f"    User[{i}]: {clean}")
        if len(s["user_messages"]) > 5:
            print(f"    ... and {len(s['user_messages']) - 5} more user messages")
    print()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: session_summary.py <file.jsonl> [file2.jsonl ...]")
        sys.exit(1)

    total_cost = 0.0
    for path in sys.argv[1:]:
        s = summarize(path)
        print_summary(s)
        total_cost += s.get("cost_usd", 0)

    if len(sys.argv) > 2:
        print(f"  TOTAL COST: ${total_cost:.4f}")
