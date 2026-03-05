#!/usr/bin/env python3
"""Find proxy rulesets that had no matching requests in session logs.

Scans JSONL session logs for ``http_proxy_request`` events (with
``allowed: true``) and replays the domain-glob + path-regex + method
matching logic to determine which ruleset each request belongs to.
Rulesets with zero matches are reported as unused.

Usage:
    python3 find_unused_rulesets.py ~/foreman-logs/2026/02/*/*.jsonl
    python3 find_unused_rulesets.py --rulesets-path /path/to/rulesets.py ~/foreman-logs/2026/02/*/*.jsonl
    python3 find_unused_rulesets.py --last-month ~/foreman-logs/

The ``--last-month`` flag auto-expands the logs directory to cover the
calendar month before today.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path


# -- Minimal reimplementation of the matching logic --------------------------
# Kept self-contained so this script works without importing from foreman.
# Canonical implementation: foreman.config._domain_glob_to_regex
# Keep in sync if the matching rules change.


def _domain_glob_to_regex(pattern: str) -> str:
    """Convert a domain glob (``*``/``?``) to a regex for ``fullmatch``."""
    parts: list[str] = []
    for ch in pattern:
        if ch == "*":
            parts.append("[a-z0-9-]*")
        elif ch == "?":
            parts.append("[a-z0-9-]")
        else:
            parts.append(re.escape(ch))
    return "".join(parts)


@dataclass(frozen=True)
class Rule:
    domain_glob: str
    path_regex: str = ".+"
    methods: frozenset[str] = frozenset(("GET", "HEAD"))

    domain_re: re.Pattern[str] = field(init=False, repr=False)
    path_re: re.Pattern[str] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "domain_re", re.compile(_domain_glob_to_regex(self.domain_glob))
        )
        object.__setattr__(self, "path_re", re.compile(self.path_regex))

    def matches(self, host: str, method: str, path: str) -> bool:
        if not self.domain_re.fullmatch(host):
            return False
        if not self.path_re.fullmatch(path):
            return False
        if self.methods and method.upper() not in self.methods:
            return False
        return True


# -- Load rulesets -----------------------------------------------------------


def _find_rulesets_path() -> Path:
    """Locate ``config/rulesets.py`` relative to the repo root."""
    # Walk up from this script to find the repo root (contains pyproject.toml).
    candidate = Path(__file__).resolve().parent
    for _ in range(10):
        if (candidate / "pyproject.toml").exists():
            p = candidate / "config" / "rulesets.py"
            if p.exists():
                return p
        candidate = candidate.parent
    raise FileNotFoundError(
        "Cannot find config/rulesets.py — pass --rulesets-path explicitly"
    )


def load_rulesets(path: Path) -> dict[str, list[Rule]]:
    """Load ``BUILTIN_RULESETS`` from *path* and convert to lightweight Rules."""
    namespace: dict = {}
    source = path.read_text()
    exec(compile(source, str(path), "exec"), namespace)  # noqa: S102
    raw = namespace["BUILTIN_RULESETS"]

    rulesets: dict[str, list[Rule]] = {}
    for name, rules in raw.items():
        converted: list[Rule] = []
        for r in rules:
            methods = r.methods
            if isinstance(methods, list):
                methods = frozenset(m.upper() for m in methods)
            converted.append(
                Rule(
                    domain_glob=r.domain_glob,
                    path_regex=r.path_regex,
                    methods=methods,
                )
            )
        rulesets[name] = converted
    return rulesets


# -- Scan logs ---------------------------------------------------------------


@dataclass
class ScanResult:
    counts: dict[str, int]
    total_requests: int
    unmatched: int


def scan_logs(
    log_files: list[Path],
    rulesets: dict[str, list[Rule]],
) -> ScanResult:
    """Scan logs and return per-ruleset match counts.

    Matching follows first-match semantics (same as the real proxy):
    each request is attributed to at most one ruleset.
    """
    counts: dict[str, int] = {name: 0 for name in rulesets}
    total_requests = 0
    unmatched = 0

    for log_path in log_files:
        try:
            fh = open(log_path)
        except OSError as exc:
            print(f"warning: skipping {log_path}: {exc}", file=sys.stderr)
            continue
        with fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("event") != "http_proxy_request":
                    continue
                if not ev.get("allowed"):
                    continue

                host = ev.get("host", "")
                method = ev.get("method", "GET")
                req_path = ev.get("path", "/")
                total_requests += 1

                matched = False
                for name, rules in rulesets.items():
                    for rule in rules:
                        if rule.matches(host, method, req_path):
                            counts[name] += 1
                            matched = True
                            break
                    if matched:
                        break
                if not matched:
                    unmatched += 1

    return ScanResult(counts=counts, total_requests=total_requests, unmatched=unmatched)


# -- CLI ---------------------------------------------------------------------


def _collect_files_in_range(logs_dir: Path, start: date, end: date) -> list[Path]:
    """Return all .jsonl files in the date range [start, end] inclusive."""
    files: list[Path] = []
    d = start
    while d <= end:
        day_dir = logs_dir / f"{d.year}" / f"{d.month:02d}" / f"{d.day:02d}"
        if day_dir.is_dir():
            files.extend(sorted(day_dir.glob("*.jsonl")))
        d += timedelta(days=1)
    return files


def _collect_last_month_files(logs_dir: Path) -> list[Path]:
    """Return all .jsonl files from the previous calendar month."""
    today = date.today()
    first_of_this_month = today.replace(day=1)
    end = first_of_this_month - timedelta(days=1)
    start = end.replace(day=1)
    return _collect_files_in_range(logs_dir, start, end)


def _collect_this_month_files(logs_dir: Path) -> list[Path]:
    """Return all .jsonl files from the current (partial) month."""
    today = date.today()
    return _collect_files_in_range(logs_dir, today.replace(day=1), today)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Find proxy rulesets with no matching requests in session logs.",
    )
    parser.add_argument(
        "log_files",
        nargs="*",
        help="JSONL session log files (or use --last-month / --this-month)",
    )
    parser.add_argument(
        "--rulesets-path",
        type=Path,
        default=None,
        help="Path to config/rulesets.py (auto-detected if omitted)",
    )
    parser.add_argument(
        "--last-month",
        metavar="LOGS_DIR",
        type=Path,
        default=None,
        help="Scan all logs from the previous calendar month under LOGS_DIR",
    )
    parser.add_argument(
        "--this-month",
        metavar="LOGS_DIR",
        type=Path,
        default=None,
        help="Scan all logs from the current (partial) month under LOGS_DIR",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output results as JSON instead of human-readable text",
    )
    args = parser.parse_args()

    # Collect log files.
    log_files: list[Path] = []
    if args.last_month:
        log_files = _collect_last_month_files(args.last_month)
    elif args.this_month:
        log_files = _collect_this_month_files(args.this_month)

    for f in args.log_files:
        log_files.append(Path(f))

    if not log_files:
        print("error: no log files specified", file=sys.stderr)
        parser.print_usage(sys.stderr)
        sys.exit(1)

    # Load rulesets.
    rulesets_path = args.rulesets_path or _find_rulesets_path()
    rulesets = load_rulesets(rulesets_path)

    # Scan.
    result = scan_logs(log_files, rulesets)

    unused = sorted(name for name, count in result.counts.items() if count == 0)
    used = {name: count for name, count in sorted(result.counts.items()) if count > 0}

    if args.json:
        json.dump(
            {
                "used": used,
                "unused": unused,
                "log_files_scanned": len(log_files),
                "total_requests": result.total_requests,
                "unmatched_requests": result.unmatched,
            },
            sys.stdout,
            indent=2,
        )
        sys.stdout.write("\n")
    else:
        print(f"Scanned {len(log_files)} log files ({result.total_requests} allowed requests)")
        print(f"Rulesets loaded: {len(rulesets)}")
        print()
        print("Used rulesets:")
        for name, count in sorted(used.items(), key=lambda x: -x[1]):
            print(f"  {name}: {count} matching requests")
        if result.unmatched:
            print(f"\n  ({result.unmatched} requests matched no ruleset)")
        print()
        if unused:
            print(f"UNUSED rulesets ({len(unused)}):")
            for name in unused:
                print(f"  {name}")
        else:
            print("All rulesets had at least one matching request.")

    sys.exit(0 if not unused else 2)


if __name__ == "__main__":
    main()
