"""Parse Foreman JSONL session logs into structured session data."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from foreman.pricing import estimate_cost

TERMINAL_EVENTS = frozenset(
    {
        "session_end",
        "timeout",
        "phonehome_logs",
        "agent_end_session",
        "session_shutdown",
    }
)

TERMINAL_STATUSES = frozenset({"completed", "error", "timeout"})

# Cache for terminal sessions keyed by (path, mtime).  Terminal sessions
# will never produce new log events, so re-parsing them on every poll is
# pure waste.  The mtime check is a safety net: if the file is somehow
# rewritten the stale entry is evicted automatically.
_session_cache: dict[tuple[str, float], "SessionInfo"] = {}

# agent_message types that are visible to the user in the chat integration.
# "final_message" comes from the normal phonehome path; "api_message" comes
# from the agent calling POST /session/message.
USER_VISIBLE_MSG_TYPES = frozenset({"final_message", "api_message"})

MR_URL_RE = re.compile(
    r"https?://[^/]+/([^/]+/[^/]+)/-/merge_requests/(\d+)", re.IGNORECASE
)


@dataclass
class MergeRequest:
    project: str
    iid: int
    title: str | None = None
    url: str = ""

    def to_dict(self):
        return {
            "project": self.project,
            "iid": self.iid,
            "title": self.title,
            "url": self.url,
        }


@dataclass
class ToolCall:
    ts: str
    name: str
    description: str = ""
    detail: str = ""
    is_current: bool = False

    def to_dict(self):
        return {
            "ts": self.ts,
            "name": self.name,
            "description": self.description,
            "detail": self.detail,
            "is_current": self.is_current,
        }


@dataclass
class SessionInfo:
    name: str
    log_path: str
    integration: str = ""
    key: list[str] = field(default_factory=list)
    template: str = ""
    started_at: str = ""
    user: str = ""
    status: str = "active"  # active, waiting, idle, completed, error, timeout
    current_task: str = ""
    last_agent_message: str = ""
    recent_tools: list[ToolCall] = field(default_factory=list)
    merge_requests: list[MergeRequest] = field(default_factory=list)
    total_cost_usd: float = 0.0
    num_turns: int = 0
    end_reason: str = ""
    last_event_ts: str = ""
    duration_seconds: float = 0.0
    max_runtime: int = 0
    runtime_extensions: int = 0
    runtime_remaining_seconds: float | None = None

    def to_dict(self):
        return {
            "name": self.name,
            "integration": self.integration,
            "key": self.key,
            "template": self.template,
            "started_at": self.started_at,
            "user": self.user,
            "status": self.status,
            "current_task": self.current_task,
            "last_agent_message": self.last_agent_message,
            "recent_tools": [t.to_dict() for t in self.recent_tools],
            "merge_requests": [m.to_dict() for m in self.merge_requests],
            "total_cost_usd": round(self.total_cost_usd, 2),
            "num_turns": self.num_turns,
            "end_reason": self.end_reason,
            "last_event_ts": self.last_event_ts,
            "duration_seconds": self.duration_seconds,
            "max_runtime": self.max_runtime,
            "runtime_extensions": self.runtime_extensions,
            "runtime_remaining_seconds": self.runtime_remaining_seconds,
        }


def _extract_tool_description(
    event: dict,
) -> tuple[str, str]:
    """Extract a human-readable description and detail from a tool_use event.

    Returns (description, detail) with full untruncated content.
    Truncation for display is handled by the frontend.
    """
    name = event.get("name", "")
    inp = event.get("input", {})

    if name == "Bash":
        cmd = inp.get("command", "")
        desc = inp.get("description", "")
        return desc or "Running command", cmd

    if name == "Read":
        path = inp.get("file_path", "")
        return "Reading file", path

    if name == "Write":
        path = inp.get("file_path", "")
        return "Writing file", path

    if name == "Edit":
        path = inp.get("file_path", "")
        return "Editing file", path

    if name == "Grep":
        pattern = inp.get("pattern", "")
        path = inp.get("path", "")
        return "Searching", f'"{pattern}" in {path or "codebase"}'

    if name == "Glob":
        pattern = inp.get("pattern", "")
        return "Finding files", pattern

    if name == "Task":
        desc = inp.get("description", "")
        return "Subagent", desc

    if name == "WebFetch":
        url = inp.get("url", "")
        return "Fetching URL", url

    if name == "WebSearch":
        query = inp.get("query", "")
        return "Searching web", query

    if name == "Skill":
        skill = inp.get("skill", "")
        return "Using skill", skill

    if name == "TodoWrite":
        return "Updating todos", ""

    return name, ""


def _extract_mrs_from_text(text: str, seen: set[tuple[str, int]]) -> list[MergeRequest]:
    """Extract merge request links from text."""
    results = []
    for match in MR_URL_RE.finditer(text):
        project = match.group(1)
        iid = int(match.group(2))
        if (project, iid) not in seen:
            seen.add((project, iid))
            results.append(
                MergeRequest(
                    project=project,
                    iid=iid,
                    url=match.group(0),
                )
            )
    return results


def _determine_user(events: list[dict]) -> str:
    """Determine the primary user from user_message events."""
    for event in events:
        if event.get("event") == "user_message":
            msg = event.get("message", {})
            author = msg.get("author", "")
            if author:
                return author
    return ""


def _determine_status(events: list[dict]) -> tuple[str, str]:
    """Determine session status and end reason from events.

    Returns (status, end_reason).
    """
    if not events:
        return "active", ""

    # Check for terminal events
    for event in reversed(events):
        ev_type = event.get("event", "")
        if ev_type in TERMINAL_EVENTS:
            reason = event.get("reason", "")
            if ev_type == "timeout":
                return "timeout", "timeout"
            if ev_type == "phonehome_logs":
                return "error", "crash"
            if reason == "error":
                return "error", reason
            return "completed", reason

    # No terminal event — session is still running
    # Check if it's waiting for user input
    # Walk backwards to find the last meaningful event.
    # Only tool_use and user_message unambiguously indicate activity;
    # thought and tool_result can appear *after* a final_message as
    # part of SDK cleanup logging, so they are not reliable signals.
    for event in reversed(events):
        ev_type = event.get("event", "")
        if ev_type == "agent_message" and event.get("type") in USER_VISIBLE_MSG_TYPES:
            msg = (event.get("message") or "").strip()
            if msg == "NO_RESPONSE":
                # Agent declined to respond (e.g. multi-user chat,
                # irrelevant message) — it's idle, not waiting for input
                return "idle", ""
            return "waiting", ""
        if ev_type == "tool_use":
            return "active", ""
        if ev_type == "user_message":
            # Just received a user message, agent should be processing
            return "active", ""

    return "active", ""


def _extract_current_task(events: list[dict]) -> str:
    """Try to extract a high-level task description.

    Looks at the first user message and any TodoWrite events.
    """
    # Check for TodoWrite events (most recent first)
    for event in reversed(events):
        if event.get("event") == "tool_use" and event.get("name") == "TodoWrite":
            inp = event.get("input", {})
            todos = inp.get("todos", [])
            in_progress = [t for t in todos if t.get("status") == "in_progress"]
            if in_progress:
                t = in_progress[0]
                return t.get("activeForm", t.get("content", ""))
            # Fall back to first pending
            pending = [t for t in todos if t.get("status") == "pending"]
            if pending:
                return pending[0].get("content", "")

    # Fall back to first user message (truncated)
    for event in events:
        if event.get("event") == "user_message":
            content = event.get("message", {}).get("content", "")
            # Strip @mentions
            content = re.sub(r"@\*\*[^*]+\*\*\s*", "", content).strip()
            if len(content) > 100:
                content = content[:97] + "..."
            return content

    return ""


def parse_session_log(log_path: Path) -> SessionInfo:
    """Parse a single JSONL session log file into a SessionInfo."""
    session = SessionInfo(
        name=log_path.stem,
        log_path=str(log_path),
    )

    events: list[dict] = []
    try:
        with open(log_path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return session

    if not events:
        return session

    # Extract basic info from session_start
    for event in events:
        if event.get("event") == "session_start":
            session.integration = event.get("integration_name", "")
            session.key = event.get("key", [])
            session.template = event.get("template", "")
            session.started_at = event.get("ts", "")
            session.max_runtime = event.get("max_runtime", 0)
            break

    # Count runtime extensions and track the last one
    last_extension_ts: str = ""
    last_extension_remaining: int = 0
    for event in events:
        if event.get("event") == "runtime_extension" and event.get("granted") is True:
            session.runtime_extensions += 1
            last_extension_ts = event.get("ts", "")
            last_extension_remaining = event.get("new_remaining", 0)

    # User
    session.user = _determine_user(events)

    # Status
    session.status, session.end_reason = _determine_status(events)

    # Current task
    session.current_task = _extract_current_task(events)

    # Last agent message (for waiting status display)
    # Skip NO_RESPONSE — agent declining to respond in multi-user chat
    for event in reversed(events):
        is_final = (
            event.get("event") == "agent_message"
            and event.get("type") in USER_VISIBLE_MSG_TYPES
        )
        if is_final:
            msg = (event.get("message") or "").strip()
            if msg and msg != "NO_RESPONSE":
                if len(msg) > 200:
                    msg = msg[:197] + "..."
                session.last_agent_message = msg
                break

    # Cost: sum estimated costs from llm_api_call events.
    # Uses the pricing module to compute cost from token counts, so this
    # works for both old logs (before estimated_cost_usd was logged) and new.
    for event in events:
        if event.get("event") == "llm_api_call":
            cost = estimate_cost(
                event.get("model", ""),
                input_tokens=event.get("input_tokens", 0),
                output_tokens=event.get("output_tokens", 0),
                cache_creation_input_tokens=event.get("cache_creation_input_tokens", 0),
                cache_read_input_tokens=event.get("cache_read_input_tokens", 0),
            )
            if cost is not None:
                session.total_cost_usd += cost

    # Turns from last final agent_message
    for event in reversed(events):
        is_final = (
            event.get("event") == "agent_message"
            and event.get("type") == "final_message"
        )
        if is_final:
            session.num_turns = event.get("num_turns", 0)
            break

    # Recent activity (last 4 tool calls + intermediate messages)
    activity_events = []
    for event in events:
        if event.get("event") == "tool_use":
            desc, detail = _extract_tool_description(event)
            # Truncate for the compact card view
            if len(detail) > 80:
                detail = detail[:80]
            activity_events.append(
                ToolCall(
                    ts=event.get("ts", ""),
                    name=event.get("name", ""),
                    description=desc,
                    detail=detail,
                )
            )
        elif event.get("event") == "agent_message":
            msg_type = event.get("type", "")
            if msg_type not in USER_VISIBLE_MSG_TYPES:
                content = (event.get("message") or "").strip()
                if content and content != "NO_RESPONSE":
                    if len(content) > 80:
                        content = content[:77] + "..."
                    activity_events.append(
                        ToolCall(
                            ts=event.get("ts", ""),
                            name="Thought",
                            description=content,
                        )
                    )

    # Take last 4, mark the last one as current if session is active
    session.recent_tools = activity_events[-4:]
    if session.recent_tools and session.status == "active":
        session.recent_tools[-1].is_current = True

    # Merge requests — scan chat-visible messages for MR URLs.
    # Only look at user messages and final agent replies (the messages
    # that actually appear in the integration conversation).  Scanning tool
    # results would surface old/unrelated MRs from CLI output, file
    # reads, or other internal tool activity.
    seen_mrs: set[tuple[str, int]] = set()
    for event in events:
        ev_type = event.get("event", "")
        text = ""
        if ev_type == "agent_message" and event.get("type") in USER_VISIBLE_MSG_TYPES:
            text = event.get("message") or ""
        elif ev_type == "user_message":
            text = (event.get("message") or {}).get("content", "")

        if text:
            mrs = _extract_mrs_from_text(text, seen_mrs)
            session.merge_requests.extend(mrs)

    # Keep only last 3 MRs (most recently linked)
    session.merge_requests = session.merge_requests[-3:]

    # Timestamps
    session.last_event_ts = events[-1].get("ts", "")
    if session.started_at and session.last_event_ts:
        try:
            start = datetime.fromisoformat(session.started_at)
            end = datetime.fromisoformat(session.last_event_ts)
            session.duration_seconds = (end - start).total_seconds()
        except (ValueError, TypeError):
            pass

    # Runtime remaining (only for non-terminal sessions)
    if (
        session.max_runtime > 0
        and session.started_at
        and session.status in ("active", "waiting", "idle")
    ):
        try:
            now = datetime.now(UTC)
            if last_extension_ts and last_extension_remaining:
                # Use the last extension's timestamp + remaining for accuracy
                ext_time = datetime.fromisoformat(last_extension_ts)
                elapsed_since_ext = (now - ext_time).total_seconds()
                session.runtime_remaining_seconds = max(
                    0, last_extension_remaining - elapsed_since_ext
                )
            else:
                # No extensions — simple calculation from start
                start = datetime.fromisoformat(session.started_at)
                elapsed = (now - start).total_seconds()
                session.runtime_remaining_seconds = max(
                    0, session.max_runtime - elapsed
                )
        except (ValueError, TypeError):
            pass

    return session


@dataclass
class TimelineEntry:
    ts: str
    kind: str  # "user", "agent", "thought", "tool", "tool_result", "status"
    content: str = ""
    author: str = ""
    tool_name: str = ""
    tool_detail: str = ""

    def to_dict(self):
        return {
            "ts": self.ts,
            "kind": self.kind,
            "content": self.content,
            "author": self.author,
            "tool_name": self.tool_name,
            "tool_detail": self.tool_detail,
        }


def parse_session_detail(log_path: Path) -> dict:
    """Parse a session log into full detail including timeline.

    Returns a dict with session info + timeline entries.
    """
    session = parse_session_log(log_path)
    timeline: list[TimelineEntry] = []

    events: list[dict] = []
    try:
        with open(log_path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        pass

    for event in events:
        ev_type = event.get("event", "")
        ts = event.get("ts", "")

        if ev_type == "user_message":
            msg = event.get("message", {})
            content = msg.get("content", "")
            author = msg.get("author", "")
            # Strip @mentions
            content = re.sub(r"@\*\*[^*]+\*\*\s*", "", content).strip()
            if content:
                timeline.append(
                    TimelineEntry(ts=ts, kind="user", content=content, author=author)
                )

        elif ev_type == "agent_message":
            msg_type = event.get("type", "")
            content = (event.get("message") or "").strip()
            if content and content != "NO_RESPONSE":
                kind = "agent" if msg_type in USER_VISIBLE_MSG_TYPES else "thought"
                timeline.append(TimelineEntry(ts=ts, kind=kind, content=content))

        elif ev_type == "tool_use":
            desc, detail = _extract_tool_description(event)
            name = event.get("name", "")
            timeline.append(
                TimelineEntry(
                    ts=ts,
                    kind="tool",
                    tool_name=name,
                    tool_detail=detail or desc,
                )
            )

        elif ev_type == "tool_result":
            content = event.get("content", "")
            if content:
                # Truncate very long results
                if len(content) > 2000:
                    content = content[:1997] + "..."
                timeline.append(
                    TimelineEntry(ts=ts, kind="tool_result", content=content)
                )

        elif ev_type == "context_compaction":
            timeline.append(
                TimelineEntry(
                    ts=ts,
                    kind="status",
                    content="Context window compacted by the SDK",
                )
            )

    result = session.to_dict()
    result["timeline"] = [t.to_dict() for t in timeline]
    result["log_path"] = str(log_path)
    return result


def find_session_log(logs_dir: Path, name: str, days: int = 7) -> Path | None:
    """Find a session log file by session name, searching recent days."""
    now = datetime.now(UTC)
    for day_offset in range(days):
        day = (now - timedelta(days=day_offset)).date()
        day_dir = logs_dir / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}"
        if not day_dir.is_dir():
            continue
        candidate = day_dir / f"{name}.jsonl"
        if candidate.is_file():
            return candidate
    return None


def _cached_parse_session_log(log_path: Path) -> SessionInfo:
    """Parse a session log, returning a cached result for terminal sessions."""
    mtime = log_path.stat().st_mtime
    key = (str(log_path), mtime)
    cached = _session_cache.get(key)
    if cached is not None:
        return cached
    session = parse_session_log(log_path)
    if session.status in TERMINAL_STATUSES:
        _session_cache[key] = session
    return session


def discover_sessions(logs_dir: Path, days: int = 1) -> list[SessionInfo]:
    """Discover and parse all session logs from recent days."""
    sessions = []
    seen_paths: set[str] = set()
    now = datetime.now(UTC)

    for day_offset in range(days):
        day = (now - timedelta(days=day_offset)).date()
        day_dir = logs_dir / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}"
        if not day_dir.is_dir():
            continue
        for log_file in sorted(day_dir.glob("*.jsonl")):
            seen_paths.add(str(log_file))
            session = _cached_parse_session_log(log_file)
            sessions.append(session)

    # Evict cache entries for files no longer in the discovery window.
    for key in list(_session_cache):
        if key[0] not in seen_paths:
            del _session_cache[key]

    return sessions
