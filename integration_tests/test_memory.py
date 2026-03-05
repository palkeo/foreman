"""Integration test: persistent agent memory across sessions.

Verifies that:
1. An agent can write to ~/memory.md during a session.
2. A subsequent session with the same key sees the persisted memory.
3. Foreman commits the memory change to a per-profile git repo.
"""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from fake_integration import TEMPLATE_NAME, get_capabilities, run_agent_task

from foreman.config import ProfileConfig

PROFILE_NAME = "test-memory"


def _make_profile() -> ProfileConfig:
    caps = get_capabilities("anthropic")
    caps["memory"] = {"type": "memory"}
    return ProfileConfig(
        template=TEMPLATE_NAME,
        name=PROFILE_NAME,
        internet=False,
        max_runtime=120,
        capabilities=caps,
    )


def test_memory_persists_across_sessions():
    """Write memory in session 1, verify it's loaded in session 2."""
    profile = _make_profile()

    with tempfile.TemporaryDirectory() as tmp:
        data_root = Path(tmp)
        key = ("test-stream", "test-topic")

        # Session 1: write a known string to ~/memory.md
        run_agent_task(
            task_text=(
                "Write the following exact text to ~/memory.md (overwrite the file):\n"
                "MEMORY_TEST_VALUE=42\n"
                "Then respond with exactly: WRITE_OK"
            ),
            profile=profile,
            session_name="test-memory-write",
            data_root=data_root,
            key=key,
            stop_when=lambda r: "WRITE_OK" in r,
        )

        # Session 2: read ~/memory.md and report its contents
        replies = run_agent_task(
            task_text=(
                "Read the file ~/memory.md and report its contents. "
                "Your response must contain the exact contents of the file."
            ),
            profile=profile,
            session_name="test-memory-read",
            data_root=data_root,
            key=key,
            stop_when=lambda r: "MEMORY_TEST_VALUE" in r,
        )

        # Verify session 2 saw the memory from session 1.
        assert any("MEMORY_TEST_VALUE=42" in r for r in replies), (
            f"Expected MEMORY_TEST_VALUE=42 in replies, got: {replies}"
        )

        # Verify git history in the per-profile memory repo.
        memory_repo = data_root / "memory" / PROFILE_NAME
        assert (memory_repo / ".git").is_dir(), "Memory git repo not created"

        result = subprocess.run(
            ["git", "log", "--oneline"],
            cwd=memory_repo,
            capture_output=True,
            text=True,
        )
        assert "test-memory-write" in result.stdout, (
            f"Expected commit from test-memory-write, got: {result.stdout}"
        )
