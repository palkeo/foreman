"""Integration test: network isolation for containers.

Verifies that containers with internet=False cannot reach the internet,
while containers with internet=True can.  Sets up containers through the
normal pipeline (bridge discovery, ACL, DNS block) and then uses
incus exec to test connectivity directly.

Requires:
- Incus installed and accessible.
- A stopped container named 'foreman-template'.
"""

from __future__ import annotations

import contextlib
import json
import time
from unittest.mock import MagicMock

import pytest
from fake_integration import FakeIntegration

from foreman import incus
from foreman.api import start_api_server
from foreman.capabilities import build_capabilities
from foreman.config import (
    Config,
    IncusConfig,
    ProfileConfig,
    ServerConfig,
)
from foreman.session import Session, SessionManager

TEMPLATE_NAME = "foreman-template-anthropic"


def _pre_start_container(
    profile: ProfileConfig,
    config: Config,
    session: Session,
    session_manager: SessionManager,
) -> None:
    """Create and start a container with the same setup as run_session.

    Caller must stop the container (via session.container_name).
    """
    container_name = session.container_name

    session.capabilities = build_capabilities(profile, config)
    bridge = incus.get_template_bridge(TEMPLATE_NAME)
    bridge_ip = incus.get_bridge_ip(bridge)

    incus.create_instance(TEMPLATE_NAME, container_name)
    incus.harden_nic(container_name)

    # Push /etc/foreman-secret so the phone-home service doesn't crash on startup
    secret_data = json.dumps(
        {
            "secret": session.secret,
            "host": bridge_ip,
            "port": 0,  # dummy — we won't actually connect
        }
    )
    incus.push_bytes(
        container_name, secret_data.encode(), "/etc/foreman-secret", mode="0644"
    )

    session.api_base = f"http://{bridge_ip}:{config.server.port}"
    from foreman.capabilities import SetupContext

    ctx = SetupContext(
        bridge_ip=bridge_ip,
        session=session,
        config=config,
    )
    for cap in session.capabilities:
        cap.pre_start_container(ctx)

    incus.start_instance(container_name)
    incus.wait_for_agent(container_name, config.incus.timeout)
    incus.wait_for_network(container_name, config.incus.timeout)

    # Apply network restrictions AFTER DHCP completes — matching production
    # ordering in session.py.  When an ACL is active, the nftables OUTPUT
    # chain drops DHCP Offers from dnsmasq to the container (they aren't
    # conntrack-related to the broadcast Discovery), preventing IPv4 setup.
    if not profile.internet:
        acl_name = incus.ensure_profile_acl("test", bridge)
        incus.restrict_network(container_name, acl_name)
        incus.block_dns(container_name)

    # Push the MITM CA cert so HTTPS through the proxy is trusted.
    from foreman.proxy.ca import CA_CONTAINER_PATH, get_ca

    ca = get_ca()
    incus.push_bytes(
        container_name,
        ca.ca_cert_pem,
        CA_CONTAINER_PATH,
        mode="0644",
    )
    incus.exec_command(container_name, ["update-ca-certificates"], timeout=30)

    for cap in session.capabilities:
        cap.post_start_container(ctx)


@pytest.mark.parametrize(
    ("internet", "expected_reachable"),
    [
        pytest.param(True, True, id="internet-allowed"),
        pytest.param(False, False, id="internet-blocked"),
    ],
)
def test_network_isolation(internet, expected_reachable):
    """Verify containers can/cannot reach the internet based on profile.

    Uses incus exec to curl www.google.com from inside the container.
    """
    integration = FakeIntegration()
    session_manager = SessionManager()

    api_server = start_api_server(session_manager, 0)
    api_port = api_server.server_address[1]

    container_name = None
    try:
        profile = ProfileConfig(
            template=TEMPLATE_NAME,
            internet=internet,
            max_runtime=30,
        )
        config = Config(
            profiles={"test": profile},
            integrations=[],
            incus=IncusConfig(timeout=60),
            server=ServerConfig(port=api_port),
        )
        session = Session(
            name="test-net",
            key=("test",),
            reply_handle=None,
            integration=integration,
            profile=profile,
            audit_log=MagicMock(),
        )
        session_manager.register(session)
        container_name = session.container_name

        _pre_start_container(profile, config, session, session_manager)

        # Retry a few times: wait_for_network only checks for a default route,
        # but DNS resolution may not be ready immediately after boot.
        reachable = False
        for _ in range(5):
            result = incus.exec_command(
                container_name,
                [
                    "sh",
                    "-c",
                    "curl -sf --max-time 1 http://www.google.com >/dev/null 2>&1",
                ],
                timeout=10,
            )
            reachable = result.returncode == 0
            if reachable or not expected_reachable:
                break
            time.sleep(1)

        assert reachable == expected_reachable, (
            f"Expected internet {'reachable' if expected_reachable else 'blocked'}, "
            f"got returncode={result.returncode}"
        )

    finally:
        if container_name:
            with contextlib.suppress(Exception):
                incus.delete_instance(container_name)
        api_server.shutdown()


