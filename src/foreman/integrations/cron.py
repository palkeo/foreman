"""Cron integration: scheduled sessions from crons/*.md definitions."""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from foreman.audit import SessionLog
from foreman.config import Config, ProfileConfig
from foreman.session import Session, SessionManager, next_session_name

logger = logging.getLogger(__name__)

# How often (seconds) the scheduler checks whether a job is due.
_TICK_INTERVAL = 30

# How often (seconds) the scheduler reloads cron definitions from disk.
_RELOAD_INTERVAL = 600


@dataclass(frozen=True)
class CronJob:
    """A parsed cron job definition."""

    name: str
    description: str
    cron: str
    profile: str
    timeout: int
    enabled: bool
    prompt: str
    source_path: Path

    # Parsed cron fields, set in __post_init__ (frozen dataclass).
    _fields: tuple[set[int], ...] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "_fields", parse_cron_expr(self.cron))

    def matches(self, dt: datetime) -> bool:
        """Return True if the cron expression matches the given datetime."""
        fields = self._fields
        minute, hour, dom, month, dow = fields
        return (
            dt.minute in minute
            and dt.hour in hour
            and dt.day in dom
            and dt.month in month
            and dt.weekday() in dow  # Python: Mon=0, Sun=6
        )


def parse_cron_expr(expr: str) -> tuple[set[int], ...]:
    """Parse a 5-field cron expression into sets of matching values.

    Fields: minute(0-59) hour(0-23) day-of-month(1-31) month(1-12) day-of-week(0-6)
    Supports: *, */N, N, N-M, N-M/S, and comma-separated combinations.

    Day-of-week: 0=Monday ... 6=Sunday (Python convention).
    Cron convention (0=Sunday, 1=Monday, ..., 7=Sunday) is converted.
    """
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValueError(
            f"Cron expression must have 5 fields, got {len(parts)}: {expr!r}"
        )

    ranges = [
        (0, 59),  # minute
        (0, 23),  # hour
        (1, 31),  # day of month
        (1, 12),  # month
        (0, 7),  # day of week (cron allows 0-7, both 0 and 7 = Sunday)
    ]

    result: list[set[int]] = []
    for i, (part, (lo, hi)) in enumerate(zip(parts, ranges, strict=True)):
        values: set[int] = set()
        for token in part.split(","):
            values |= _parse_cron_field(token.strip(), lo, hi)

        # Convert cron dow (0=Sun,1=Mon,...,7=Sun) to Python (0=Mon,...,6=Sun).
        if i == 4:
            converted: set[int] = set()
            for v in values:
                if v == 0 or v == 7:
                    converted.add(6)  # Sunday
                else:
                    converted.add(v - 1)  # Mon=0, Tue=1, ...
            values = converted

        result.append(values)

    return tuple(result)


def _parse_cron_field(token: str, lo: int, hi: int) -> set[int]:
    """Parse a single cron field token (e.g. '*/5', '1-3', '7')."""
    # Wildcard: * or */step
    if token.startswith("*"):
        step = 1
        if "/" in token:
            step = int(token.split("/")[1])
        return set(range(lo, hi + 1, step))

    # Range: N-M or N-M/S
    if "-" in token:
        range_part, *step_parts = token.split("/")
        step = int(step_parts[0]) if step_parts else 1
        start_s, end_s = range_part.split("-")
        start, end = int(start_s), int(end_s)
        return set(range(start, end + 1, step))

    # Single value
    return {int(token)}


# ---------------------------------------------------------------------------
# Cron file parser
# ---------------------------------------------------------------------------

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)

# Simple YAML-like key: value parser (avoids adding a PyYAML dependency).
_KV_RE = re.compile(r"^(\w+)\s*:\s*(.+)$", re.MULTILINE)


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Extract YAML-ish frontmatter and the remaining body.

    Returns (frontmatter_dict, body).
    Raises ValueError if no frontmatter block is found.
    """
    m = _FRONTMATTER_RE.match(text)
    if m is None:
        raise ValueError("Missing frontmatter (---) block")
    raw_yaml = m.group(1)
    body = text[m.end() :]

    kvs: dict[str, str] = {}
    for kv_match in _KV_RE.finditer(raw_yaml):
        kvs[kv_match.group(1)] = kv_match.group(2).strip()

    return kvs, body


def load_cron_file(path: Path) -> CronJob:
    """Parse a single cron definition file.

    Raises ValueError for invalid or incomplete definitions.
    """
    text = path.read_text()
    kvs, body = _parse_frontmatter(text)

    name = kvs.get("name", "")
    if not name:
        raise ValueError(f"{path}: missing 'name' in frontmatter")

    cron_expr = kvs.get("cron", "")
    if not cron_expr:
        raise ValueError(f"{path}: missing 'cron' in frontmatter")

    profile = kvs.get("profile", "")
    if not profile:
        raise ValueError(f"{path}: missing 'profile' in frontmatter")

    description = kvs.get("description", "")
    timeout = int(kvs["timeout"])

    enabled_raw = kvs.get("enabled", "true").lower()
    enabled = enabled_raw not in ("false", "no", "0")

    prompt = body.strip()
    if not prompt:
        raise ValueError(f"{path}: empty prompt (body after frontmatter)")

    return CronJob(
        name=name,
        description=description,
        cron=cron_expr,
        profile=profile,
        timeout=timeout,
        enabled=enabled,
        prompt=prompt,
        source_path=path,
    )


def load_cron_dir(cron_dir: Path) -> list[CronJob]:
    """Load all cron definitions from a directory.

    Skips README.md and files that fail to parse (with a warning).
    """
    jobs: list[CronJob] = []
    if not cron_dir.is_dir():
        logger.warning("Cron directory does not exist: %s", cron_dir)
        return jobs

    seen_names: set[str] = set()
    for path in sorted(cron_dir.glob("*.md")):
        if path.name.lower() == "readme.md":
            continue
        try:
            job = load_cron_file(path)
        except Exception:
            logger.warning("Failed to parse cron file %s", path, exc_info=True)
            continue
        if job.name in seen_names:
            logger.warning("Duplicate cron job name %r in %s, skipping", job.name, path)
            continue
        seen_names.add(job.name)
        jobs.append(job)
        logger.debug("Loaded cron job %r from %s", job.name, path)

    return jobs


# ---------------------------------------------------------------------------
# Message type (satisfies session.Message protocol)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Message:
    """A message for cron sessions (only used for initial prompt delivery)."""

    author: str
    content: str
    timestamp: str

    def to_json(self) -> dict:
        return {
            "author": self.author,
            "timestamp": self.timestamp,
            "content": self.content,
        }

    def to_agent(self) -> str:
        return f"[{self.author}] {self.content}"


# ---------------------------------------------------------------------------
# Integration
# ---------------------------------------------------------------------------


class Integration:
    """Cron integration that schedules sessions based on crons/*.md files."""

    INTEGRATION_NAME = "cron"
    REQUIRED_SETTINGS = ("cron_dir",)

    def __init__(
        self,
        config: Config,
        profiles: dict[str, ProfileConfig],
        session_manager: SessionManager,
        cron_dir: Path,
    ) -> None:
        self.config = config
        self.profiles = profiles
        self.session_manager = session_manager
        self.cron_dir = cron_dir
        self.self_identifier = "cron-scheduler"
        self.active_sessions: dict[tuple[str, ...], Session] = {}
        self.lock = threading.Lock()
        # Track which (job_name, minute_key) combinations already fired
        # to avoid double-firing within the same minute.
        self._fired: set[tuple[str, str]] = set()
        self._jobs: list[CronJob] = []

    @classmethod
    def from_entry(
        cls,
        config: Config,
        settings: dict[str, Any],
        profile: ProfileConfig,
        session_manager: SessionManager,
    ) -> Integration:
        """Create from integration settings dict.

        The cron integration uses *all* profiles (not just one), because
        each cron job specifies its own profile in the frontmatter.
        The ``profile`` argument is required by the config system but is
        not used here — each cron file's ``profile`` field takes
        precedence.
        """
        for fld in cls.REQUIRED_SETTINGS:
            if fld not in settings:
                raise KeyError(f"Missing required field '{fld}' for cron integration")

        cron_dir = Path(settings["cron_dir"]).expanduser()

        return cls(
            config=config,
            profiles=config.profiles,
            session_manager=session_manager,
            cron_dir=cron_dir,
        )

    def run(self) -> None:
        """Block forever, checking cron schedules on each tick."""
        logger.info("Starting cron integration, cron_dir=%s", self.cron_dir)
        self._reload_jobs()

        last_reload = time.monotonic()

        while True:
            now = datetime.now(tz=UTC)

            # Periodically reload cron definitions.
            if time.monotonic() - last_reload > _RELOAD_INTERVAL:
                self._reload_jobs()
                last_reload = time.monotonic()

            # Prune old _fired entries (anything not in the current minute).
            minute_key = now.strftime("%Y-%m-%dT%H:%M")
            self._fired = {(name, mk) for name, mk in self._fired if mk == minute_key}

            for job in self._jobs:
                if not job.enabled:
                    continue

                if not job.matches(now):
                    continue

                fire_key = (job.name, minute_key)
                if fire_key in self._fired:
                    continue

                self._fired.add(fire_key)
                self._dispatch_job(job, now)

            time.sleep(_TICK_INTERVAL)

    def _reload_jobs(self) -> None:
        """Reload cron definitions from disk."""
        jobs = load_cron_dir(self.cron_dir)
        names = [j.name for j in jobs]
        logger.info(
            "Loaded %d cron jobs: %s",
            len(jobs),
            ", ".join(names) if names else "(none)",
        )
        self._jobs = jobs

    def _dispatch_job(self, job: CronJob, now: datetime) -> None:
        """Launch a session for a cron job."""
        profile = self.profiles.get(job.profile)
        if profile is None:
            logger.error(
                "Cron job %r references unknown profile %r, skipping",
                job.name,
                job.profile,
            )
            return

        key = ("cron", job.name)

        with self.lock:
            if key in self.active_sessions:
                logger.info(
                    "Cron job %r already has an active session, skipping",
                    job.name,
                )
                return
            session_name = next_session_name(profile.name, self.INTEGRATION_NAME)
            audit_log = SessionLog(session_name, self.config.log_root)
            reply_handle = {
                "job_name": job.name,
                "description": job.description,
                "trigger_time": now.isoformat(),
                "cron": job.cron,
                "prompt": job.prompt,
                "timeout": job.timeout,
            }
            session = Session(
                name=session_name,
                key=key,
                reply_handle=reply_handle,
                integration=self,
                profile=profile,
                audit_log=audit_log,
            )
            self.active_sessions[key] = session

        logger.info(
            "Dispatching cron job %r as session %s (profile=%s)",
            job.name,
            session_name,
            job.profile,
        )

        session.start(self.config, self.session_manager)

    # -- Integration protocol methods ------------------------------------------

    def send_reply(self, session: Session, content: str) -> None:
        """Log the reply. Cron jobs have no interactive reply target."""
        logger.info(
            "[%s] cron job reply (%d chars): %s",
            session.name,
            len(content),
            content[:200],
        )

    def fetch_context(self, session: Session) -> tuple[list[Message], str]:
        """Return empty context — the prompt is delivered via on_session_start."""
        return [], session.reply_handle["trigger_time"]

    def agent_prompt_vars(self, session: Session) -> dict[str, str]:
        """Return template variables for the agent prompt."""
        handle = session.reply_handle
        job_name = handle["job_name"]
        trigger_time = handle["trigger_time"]
        cron = handle["cron"]

        prompt = (
            f"You are running as a scheduled cron job: {job_name}.\n"
            f'Cron spec: "{cron}". Triggered at: {trigger_time}\n'
            "IMPORTANT: There is no interactive user. Execute the task you receive. "
            "The session will be terminated automatically when you finish."
        )
        return {"integration_prompt": prompt}

    def session_start_metadata(self, session: Session) -> dict[str, object]:
        """Return empty metadata — no extra fields needed for cron yet."""
        return {}

    def on_session_start(self, session: Session) -> None:
        """Apply job-specific timeout override and deliver the cron prompt."""
        handle = session.reply_handle

        timeout = handle["timeout"]
        if timeout < session.profile.max_runtime:
            session.deadline = time.monotonic() + timeout
            session.original_timeout = timeout
            logger.debug(
                "[%s] cron job timeout override: %ds",
                session.name,
                timeout,
            )
        else:
            logger.debug(
                "[%s] cron job timeout was longer than the profile "
                "max runtime, so it was ignored: %ds",
                session.name,
                timeout,
            )

        # Deliver the cron prompt as a user message.
        session.on_user_message(
            Message(
                author="cron-scheduler",
                content=handle["prompt"],
                timestamp=handle["trigger_time"],
            )
        )

    def on_session_end(self, session: Session) -> None:
        """Deregister the session."""
        with self.lock:
            self.active_sessions.pop(session.key, None)

    def on_agent_active(self, session: Session) -> None:
        pass

    def on_agent_idle(self, session: Session) -> None:
        """Auto-shutdown cron sessions after the agent completes its turn.

        Cron jobs are single-turn: one prompt in, one response out.  When the
        SDK finishes the turn it sends a ``ResultMessage`` (forwarded as
        ``final_message`` with ``total_cost_usd``).  Shutting down here — after
        that message is already logged — ensures cost data is captured.

        Previously the agent was instructed to call the shutdown API itself,
        but that killed the session *during* the turn (as a tool call), before
        the SDK could send its ``ResultMessage``.  That caused 100% of the
        session cost to be lost from the logs.
        """
        session.request_shutdown("cron job completed")
