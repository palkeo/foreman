"""Tests for the memory module."""

from __future__ import annotations

import subprocess
from pathlib import Path

from foreman.capabilities.memory import (
    MAX_LINES,
    MemoryCapability,
    _ensure_repo,
    _read_memory,
    _save_memory,
    _slugify,
    memory_filename,
)


def test_slugify():
    assert _slugify("Hello World") == "hello-world"
    assert _slugify("foreman - alice") == "foreman-alice"
    assert _slugify("  spaces  ") == "spaces"
    assert _slugify("a/b/c") == "a-b-c"
    assert _slugify("UPPER_case") == "upper-case"


def test_memory_filename():
    assert memory_filename(("stream", "topic")) == "stream--topic.md"
    assert (
        memory_filename(("foreman - alice", "memory")) == "foreman-alice--memory.md"
    )
    assert memory_filename(("dm", "a@b.com,c@d.com")) == "dm--a-b-com-c-d-com.md"


def test__ensure_repo(tmp_path: Path):
    repo = tmp_path / "memory"
    _ensure_repo(repo)
    assert (repo / ".git").is_dir()
    # Idempotent.
    _ensure_repo(repo)
    assert (repo / ".git").is_dir()


def test_read_empty(tmp_path: Path):
    repo = tmp_path / "memory"
    _ensure_repo(repo)
    assert _read_memory(repo, ("s", "t")) == ""


def test_save_and_read(tmp_path: Path):
    repo = tmp_path / "memory"
    _ensure_repo(repo)
    key = ("stream", "topic")

    diff = _save_memory(repo, key, "hello\n", "red-signal-1")
    assert diff is not None
    assert "+hello" in diff
    assert _read_memory(repo, key) == "hello\n"

    # Verify git committed.
    result = subprocess.run(
        ["git", "log", "--oneline"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert "red-signal-1" in result.stdout


def test_save_no_change(tmp_path: Path):
    repo = tmp_path / "memory"
    _ensure_repo(repo)
    key = ("s", "t")

    _save_memory(repo, key, "content", "session-1")
    # Same content — should return None (no diff).
    assert _save_memory(repo, key, "content", "session-2") is None

    result = subprocess.run(
        ["git", "log", "--oneline"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert "session-2" not in result.stdout


def test_save_overwrites(tmp_path: Path):
    repo = tmp_path / "memory"
    _ensure_repo(repo)
    key = ("s", "t")

    _save_memory(repo, key, "v1\n", "session-1")
    diff = _save_memory(repo, key, "v2\n", "session-2")
    assert diff is not None
    assert "-v1" in diff
    assert "+v2" in diff
    assert _read_memory(repo, key) == "v2\n"

    result = subprocess.run(
        ["git", "log", "--oneline"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert "session-1" in result.stdout
    assert "session-2" in result.stdout


def test_memory_filename_empty_key():
    import pytest

    with pytest.raises(ValueError, match="must not be empty"):
        memory_filename(())


def test_memory_filename_empty_slug():
    import pytest

    with pytest.raises(ValueError, match="must not be empty after slugification"):
        memory_filename(("---",))


def test_save_truncates_too_many_lines(tmp_path: Path):
    repo = tmp_path / "memory"
    _ensure_repo(repo)
    key = ("s", "t")

    lines = [f"line {i}\n" for i in range(MAX_LINES + 50)]
    big = "".join(lines)

    _save_memory(repo, key, big, "session-1")
    stored = _read_memory(repo, key)
    assert "[TRUNCATED BY FOREMAN]" in stored
    # Only the kept lines + the marker line.
    stored_lines = stored.strip("\n").split("\n")
    assert len(stored_lines) == MAX_LINES + 1  # 100 kept + marker


def test_memory_prompt_in_capability():
    cap = MemoryCapability(name="memory")
    prompt = cap.prompt_notes()
    assert "~/memory.md" in prompt
    assert "<memory>" in prompt
