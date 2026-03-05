"""Integration test: git clone through the MITM proxy with keep-alive.

Verifies that a real Claude Code instance running inside a disconnected
container can git clone a repository through the HTTP forward proxy.
This exercises HTTP/1.1 keep-alive handling — git reuses the CONNECT
tunnel for multiple requests (GET info/refs then POST git-upload-pack).

Requires:
- Incus installed and accessible.
- A stopped container named 'foreman-template-anthropic' with git and claude installed.
- Anthropic capability configured in the foreman config directory (config/).
"""

from __future__ import annotations

from fake_integration import TEMPLATE_NAME, get_capabilities, run_agent_task

from foreman.config import HttpProxyConfig, ProfileConfig

AGENT_PROMPT = (
    "Run this exact command: "
    "git clone https://github.com/jqlang/jq.git /tmp/jq\n"
    "If the command succeeds (exit code 0), reply with exactly YES.\n"
    "If the command fails, reply with NO followed by the error output."
)


def test_git_clone_through_proxy():
    """Verify git clone works through the MITM proxy with keep-alive.

    Git clone uses HTTP keep-alive: the initial GET /info/refs and the
    subsequent POST /git-upload-pack share a single CONNECT tunnel.
    This tests that the proxy correctly handles over-read body bytes
    across keep-alive requests.
    """
    http_proxy_cfg = HttpProxyConfig(rulesets=["github"])
    profile = ProfileConfig(
        template=TEMPLATE_NAME,
        internet=False,
        max_runtime=180,
        capabilities=get_capabilities("anthropic"),
        http_proxy=http_proxy_cfg,
    )
    replies = run_agent_task(
        task_text=AGENT_PROMPT,
        profile=profile,
        session_name="test-git-clone-proxy",
        stop_when=lambda r: "YES" in r or "NO" in r,
    )

    print("Integration replies:", replies)
    assert replies, "No replies at all from integration"
    assert any("YES" in r for r in replies), (
        f"Expected 'YES' in replies, got: {replies}"
    )
