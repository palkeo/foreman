#!/usr/bin/env python3
"""Generate a cost and token usage report across session log files.

Usage: python3 scripts/cost_report.py ~/foreman-logs/2026/02/12/*.jsonl
       python3 scripts/cost_report.py ~/foreman-logs/2026/02/12/*.jsonl --by-user
       python3 scripts/cost_report.py ~/foreman-logs/2026/02/12/*.jsonl --sort cost
       python3 scripts/cost_report.py ~/foreman-logs/2026/02/12/*.jsonl --sort tokens
"""
import json
import sys
from collections import defaultdict
from pathlib import Path


def parse_session(path: str) -> dict:
    total_cost = 0.0
    total_input = 0
    total_output = 0
    total_cache_read = 0
    total_cache_create = 0
    name = Path(path).stem
    users = set()
    turns = 0

    for line in open(path):
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue

        ev = e.get("event")
        if ev == "session_start":
            name = e.get("name", name)
        elif ev == "user_message":
            author = e.get("message", {}).get("author", "")
            if author:
                users.add(author)
        elif ev == "agent_message":
            total_cost = e.get("total_cost_usd", total_cost)
            usage = e.get("usage", {})
            total_input += usage.get("input_tokens", 0)
            total_output += usage.get("output_tokens", 0)
            total_cache_read += usage.get("cache_read_input_tokens", 0)
            total_cache_create += usage.get("cache_creation_input_tokens", 0)
            turns += 1

    return {
        "name": name,
        "cost": total_cost,
        "input_tokens": total_input,
        "output_tokens": total_output,
        "cache_read": total_cache_read,
        "cache_create": total_cache_create,
        "turns": turns,
        "users": users,
    }


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = [a for a in sys.argv[1:] if a.startswith("--")]

    if not args:
        print("Usage: cost_report.py <file.jsonl> [file2.jsonl ...] [--by-user] [--sort cost|tokens]")
        sys.exit(1)

    by_user = "--by-user" in flags
    sort_key = "cost"
    for f in flags:
        if f.startswith("--sort"):
            idx = sys.argv.index(f)
            if idx + 1 < len(sys.argv):
                sort_key = sys.argv[idx + 1]

    sessions = []
    for path in args:
        s = parse_session(path)
        sessions.append(s)

    if sort_key == "tokens":
        sessions.sort(key=lambda s: s["input_tokens"] + s["output_tokens"], reverse=True)
    else:
        sessions.sort(key=lambda s: s["cost"], reverse=True)

    total_cost = 0.0
    total_in = 0
    total_out = 0

    print(f"{'Session':<35} {'Cost':>8} {'In Tok':>10} {'Out Tok':>10} {'Cache R':>10} {'Turns':>6}  Users")
    print("-" * 105)

    for s in sessions:
        users_str = ", ".join(sorted(s["users"])) if s["users"] else "-"
        print(f"{s['name']:<35} ${s['cost']:>7.4f} {s['input_tokens']:>10,} {s['output_tokens']:>10,} {s['cache_read']:>10,} {s['turns']:>6}  {users_str}")
        total_cost += s["cost"]
        total_in += s["input_tokens"]
        total_out += s["output_tokens"]

    print("-" * 105)
    print(f"{'TOTAL':<35} ${total_cost:>7.4f} {total_in:>10,} {total_out:>10,} {'':>10} {sum(s['turns'] for s in sessions):>6}")

    if by_user:
        print("\n\nCost by user:")
        user_costs = defaultdict(float)
        for s in sessions:
            per_user = s["cost"] / max(len(s["users"]), 1)
            for u in s["users"]:
                user_costs[u] += per_user
            if not s["users"]:
                user_costs["(no user)"] += s["cost"]
        for u, c in sorted(user_costs.items(), key=lambda x: -x[1]):
            print(f"  {u}: ${c:.4f}")


if __name__ == "__main__":
    main()
