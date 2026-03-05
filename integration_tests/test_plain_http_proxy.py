"""Integration test: apt-get install through the plain HTTP forward proxy.

Verifies that a real Claude Code instance running inside a disconnected
container can install a Debian package via apt-get through the plain HTTP
forward proxy (non-CONNECT path).

apt uses plain ``http://`` URLs by default for Debian repos, which go
through the proxy as regular ``GET http://host/path`` requests rather
than CONNECT tunnels.  This test exercises the ``handle_plain_http_proxy``
code path.

Requires:
- Incus installed and accessible.
- A stopped container named 'foreman-template-anthropic' with apt and claude installed.
- Anthropic capability configured in the foreman config directory (config/).
"""

from __future__ import annotations

from fake_integration import TEMPLATE_NAME, get_capabilities, run_agent_task

from foreman.config import HttpProxyConfig, ProfileConfig

AGENT_PROMPT = (
    "Run `sudo apt-get update` and then "
    "`sudo apt-get install -y flatbuffers-compiler`. "
    "Then run `flatc --version` to confirm it installed. "
    "If both commands succeed, reply with exactly YES. "
    "If anything fails, reply with NO followed by the error."
)


def test_apt_install_through_plain_http_proxy():
    """Verify Claude Code can apt-get install through the plain HTTP proxy.

    Runs a real Claude Code agent in a disconnected container that
    installs the flatbuffers-compiler package via apt-get (proxied
    through the plain HTTP forward proxy) and checks that flatc is
    available afterwards.
    """
    http_proxy_cfg = HttpProxyConfig(rulesets=["apt"])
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
        session_name="test-apt-proxy",
        stop_when=lambda r: "YES" in r or "NO" in r,
    )

    print("Integration replies:", replies)
    assert replies, "No replies at all from integration"
    assert any("YES" in r for r in replies), (
        f"Expected 'YES' in replies, got: {replies}"
    )
