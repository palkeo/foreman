"""Integration test: Claude Code agent installing a pip package through the MITM proxy.

Verifies that a real Claude Code instance running inside a disconnected
container can pip install a package through the HTTP forward proxy and
import it successfully.

Requires:
- Incus installed and accessible.
- A stopped container named 'foreman-template-anthropic' with pip and claude installed.
- Anthropic capability configured in the foreman config directory (config/).
"""

from __future__ import annotations

from fake_integration import TEMPLATE_NAME, get_capabilities, run_agent_task

from foreman.config import HttpProxyConfig, ProfileConfig

AGENT_PROMPT = (
    "Run `pip install pytest` (as user, not root). "
    "Then run `python3 -c 'import pytest; print(pytest.__version__)'`. "
    "If both commands succeed, reply with exactly YES. "
    "If anything fails, reply with NO followed by the error."
)


def test_pip_install_through_proxy():
    """Verify Claude Code can pip install pytest through the MITM proxy.

    Runs a real Claude Code agent in a disconnected container that
    installs pytest via pip (proxied through the MITM forward proxy)
    and imports it to confirm success.
    """
    http_proxy_cfg = HttpProxyConfig(rulesets=["pypi"])
    profile = ProfileConfig(
        template=TEMPLATE_NAME,
        internet=False,
        max_runtime=120,
        capabilities=get_capabilities("anthropic"),
        http_proxy=http_proxy_cfg,
    )
    replies = run_agent_task(
        task_text=AGENT_PROMPT,
        profile=profile,
        session_name="test-pip-proxy",
        stop_when=lambda r: "YES" in r or "NO" in r,
    )

    print("Integration replies:", replies)
    assert replies, "No replies at all from integration"
    assert any("YES" in r for r in replies), (
        f"Expected 'YES' in replies, got: {replies}"
    )
