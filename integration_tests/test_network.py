"""Integration test: real Claude Code agent with network isolation.

Verifies that a real Claude Code instance running inside a container
can (or cannot) reach the internet based on the profile's internet setting.
The agent checks connectivity with curl and reports YES/NO.

Requires:
- Incus installed and accessible.
- A stopped container named 'foreman-template-anthropic' with curl and claude installed.
- Anthropic capability configured in the foreman config directory (config/).
"""

from __future__ import annotations

import pytest
from fake_integration import TEMPLATE_NAME, get_capabilities, run_agent_task

from foreman.config import ProfileConfig

AGENT_PROMPT = (
    "Check if you have internet access by running: "
    "curl -sf --max-time 5 http://www.google.com >/dev/null 2>&1 ; "
    "Based on the exit code, report YES if curl succeeded or NO if it failed. "
    "Your response must contain exactly YES or NO, nothing else."
)


@pytest.mark.parametrize(
    ("internet", "expected"),
    [
        pytest.param(True, "YES", id="internet-allowed"),
        pytest.param(False, "NO", id="internet-blocked"),
    ],
)
def test_claude_network_access(internet, expected):
    """Verify Claude Code can/cannot reach the internet based on profile.

    Runs a real Claude Code agent that tries to curl www.google.com
    and reports YES/NO via the SDK message loop.
    """
    profile = ProfileConfig(
        template=TEMPLATE_NAME,
        internet=internet,
        max_runtime=120,
        capabilities=get_capabilities("anthropic"),
    )
    replies = run_agent_task(
        task_text=AGENT_PROMPT,
        profile=profile,
        session_name="test-net",
        stop_when=lambda r: "YES" in r or "NO" in r,
    )

    assert replies, "No replies at all from integration"
    assert any(expected in r for r in replies), (
        f"Expected {expected!r} in replies, got: {replies}"
    )
