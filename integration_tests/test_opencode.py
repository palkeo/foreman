"""Integration test: opencode LLM agent with verbosity toggle.

Verifies that a real opencode agent running inside a container can
answer a simple question ("what time is it?") and that the verbosity
setting controls whether intermediate messages are forwarded as replies.

With verbosity="show_final" only the final assistant message is delivered,
so we expect a single reply.  With verbosity="show_intermediate" the
intermediate messages are forwarded instead, producing multiple replies.

Requires:
- Incus installed and accessible.
- A stopped container named 'foreman-template-opencode' with opencode installed.
- OpenAI capability configured in the foreman config directory (config/).
"""

from __future__ import annotations

import logging

import pytest
from fake_integration import OPENCODE_TEMPLATE_NAME, get_capabilities, run_agent_task

from foreman.config import ProfileConfig
from foreman.session import Verbosity

logger = logging.getLogger(__name__)

AGENT_PROMPT = (
    "What time is it? Run `date` to check the current time "
    "and report the time back to me."
)


@pytest.mark.parametrize(
    "verbosity",
    [
        pytest.param(Verbosity.SHOW_FINAL, id="show-final"),
        pytest.param(Verbosity.SHOW_INTERMEDIATE, id="show-intermediate"),
    ],
)
def test_opencode_time(verbosity):
    """Verify opencode answers 'what time is it?' with verbosity settings.

    verbosity="show_final"        -> single final reply expected.
    verbosity="show_intermediate" -> multiple intermediate replies expected.
    """
    profile = ProfileConfig(
        template=OPENCODE_TEMPLATE_NAME,
        internet=False,
        max_runtime=180,
        capabilities=get_capabilities("openai"),
    )

    if verbosity is Verbosity.SHOW_INTERMEDIATE:
        # Wait for at least two intermediate messages before stopping.
        # Use a list to work around Python's closure scoping — an
        # integer cannot be rebound inside a nested function without
        # ``nonlocal``, but mutating a list element is fine.
        count = [0]

        def stop_when(content):
            if not content.startswith("👷"):
                count[0] += 1
            return count[0] >= 2
    else:

        def stop_when(content):
            return content.strip() and not content.startswith("👷")

    replies = run_agent_task(
        task_text=AGENT_PROMPT,
        profile=profile,
        session_name="test-opencode-time",
        verbosity=verbosity,
        stop_when=stop_when,
    )

    for i, reply in enumerate(replies):
        logger.info("reply[%d]: %s", i, reply[:200])

    non_system = [r for r in replies if not r.startswith("👷")]
    assert non_system, f"No agent replies, all replies: {replies}"

    if verbosity is Verbosity.SHOW_INTERMEDIATE:
        assert len(non_system) > 1, (
            f"Expected multiple replies with show_intermediate, got: {non_system}"
        )
