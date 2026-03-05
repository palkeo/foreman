"""Memory capability: persistent per-topic agent scratchpad.

When enabled, Foreman pushes ``~/memory.md`` into the container at
session start and pulls it back at session end, committing changes to
a per-profile git repository on the host.

Memory files live in a local git repository at
``{data_root}/memory/{profile_name}/``.  Each session key maps to a
single file.  Foreman commits any changes with the session name.

Configuration::

    "memory": {"type": "memory"}
"""

from __future__ import annotations

import difflib
import logging
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from foreman import incus
from foreman.capabilities import Capability
from foreman.prompt_utils import read_prompt

if TYPE_CHECKING:
    from foreman.capabilities import SetupContext

logger = logging.getLogger(__name__)

MAX_BYTES = 10_000
MAX_LINES = 100
_CONTAINER_PATH = "/home/user/memory.md"
_TRUNCATED_MARKER = "\n[TRUNCATED BY FOREMAN]\n"


# ---------------------------------------------------------------------------
# Git-backed memory store
# ---------------------------------------------------------------------------


def _slugify(text: str) -> str:
    """Convert text to a filesystem-safe slug."""
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-")


def memory_filename(key: tuple[str, ...]) -> str:
    """Derive a filename from a session key.

    Raises ``ValueError`` if the key is empty or any part slugifies to
    an empty string.
    """
    if not key:
        raise ValueError("session key must not be empty")
    parts = [_slugify(part) for part in key]
    if not all(parts):
        raise ValueError(f"key parts must not be empty after slugification: {key}")
    return "--".join(parts) + ".md"


def _run_git(
    repo: Path, *args: str, check: bool = False
) -> subprocess.CompletedProcess:
    """Run a git command in the memory repo."""
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if check and result.returncode != 0:
        raise subprocess.CalledProcessError(
            result.returncode, ["git", *args], result.stdout, result.stderr
        )
    return result


def _ensure_repo(memory_root: Path) -> None:
    """Initialize the memory git repo if it doesn't exist."""
    memory_root.mkdir(parents=True, exist_ok=True)
    if not (memory_root / ".git").exists():
        _run_git(memory_root, "init", check=True)
        _run_git(memory_root, "config", "user.email", "foreman@localhost", check=True)
        _run_git(memory_root, "config", "user.name", "Foreman", check=True)
        _run_git(
            memory_root,
            "commit",
            "--allow-empty",
            "-m",
            "init memory repo",
            check=True,
        )
        logger.info("Initialized memory repo at %s", memory_root)


def _read_memory(memory_root: Path, key: tuple[str, ...]) -> str:
    """Read the memory file for a session key.  Returns empty string if none."""
    path = memory_root / memory_filename(key)
    if path.exists():
        return path.read_text()
    return ""


def _save_memory(
    memory_root: Path,
    key: tuple[str, ...],
    content: str,
    session_name: str,
) -> str | None:
    """Write the memory file and commit if changed.

    Returns a unified diff string if the memory was updated, or ``None``
    if there was no change or the commit failed.

    Content exceeding ``MAX_LINES`` is truncated to the last whole line
    that fits, and a ``[TRUNCATED BY FOREMAN]`` marker is appended so the
    agent knows data was lost.
    """
    truncated = False
    lines = content.split("\n")
    # Drop trailing empty element from a final newline.
    if lines and lines[-1] == "":
        lines = lines[:-1]
    if len(lines) > MAX_LINES:
        logger.warning(
            "[%s] memory too many lines (%d), truncated to %d",
            session_name,
            len(lines),
            MAX_LINES,
        )
        lines = lines[:MAX_LINES]
        content = "\n".join(lines) + "\n"
        truncated = True
    if truncated:
        content = content.rstrip("\n") + _TRUNCATED_MARKER

    filename = memory_filename(key)
    path = memory_root / filename

    old_content = path.read_text() if path.exists() else ""
    if content == old_content:
        return None

    diff = "".join(
        difflib.unified_diff(
            old_content.splitlines(keepends=True),
            content.splitlines(keepends=True),
            fromfile=f"{filename} (before)",
            tofile=f"{filename} (after)",
        )
    )

    path.write_text(content)
    _run_git(memory_root, "add", filename, check=True)
    result = _run_git(memory_root, "commit", "-m", session_name)
    if result.returncode == 0:
        logger.info("Memory updated by %s: %s", session_name, filename)
        return diff
    logger.error(
        "git commit failed for %s (session %s): %s",
        filename,
        session_name,
        result.stderr.strip(),
    )
    return None


# ---------------------------------------------------------------------------
# Capability
# ---------------------------------------------------------------------------


class MemoryCapability(Capability):
    """Persistent agent memory across sessions."""

    def __init__(self, name: str, **kwargs: object) -> None:
        self.name = name

    def _memory_root(self, ctx: SetupContext) -> Path:
        return ctx.config.data_root / "memory" / ctx.session.profile.name

    def prompt_notes(self) -> str:
        return read_prompt("memory_note.txt")

    def post_start_container(self, ctx: SetupContext) -> None:
        memory_root = self._memory_root(ctx)
        _ensure_repo(memory_root)
        content = _read_memory(memory_root, ctx.session.key)
        try:
            incus.push_bytes(
                ctx.session.container_name,
                content.encode(),
                _CONTAINER_PATH,
                mode="0644",
                uid=1000,
                gid=1000,
            )
        except Exception:
            logger.warning(
                "[%s] failed to push memory to container",
                ctx.session.name,
                exc_info=True,
            )

    def on_session_end(self, ctx: SetupContext) -> None:
        memory_root = self._memory_root(ctx)
        _ensure_repo(memory_root)
        try:
            raw = incus.pull_bytes(
                ctx.session.container_name, _CONTAINER_PATH, max_size=MAX_BYTES
            )
        except Exception:
            logger.debug(
                "[%s] failed to pull memory from container",
                ctx.session.name,
                exc_info=True,
            )
            return
        diff = _save_memory(
            memory_root,
            ctx.session.key,
            raw.decode("ascii", errors="replace").replace("\ufffd", "?"),
            ctx.session.name,
        )
        if diff:
            try:
                ctx.session.integration.send_reply(
                    ctx.session,
                    f"📝 Memory updated:\n```diff\n{diff}```",
                )
            except Exception:
                logger.debug(
                    "[%s] failed to post memory diff",
                    ctx.session.name,
                    exc_info=True,
                )
