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
import time
from unittest.mock import MagicMock

import pytest
from fake_integration import FakeIntegration

from foreman import incus
from foreman.api import start_api_server
from foreman.config import (
    Config,
    IncusConfig,
    ProfileConfig,
    ServerConfig,
)
from foreman.session import Session, SessionManager, setup_instance

TEMPLATE_NAME = "foreman-template-anthropic"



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

        setup_instance(session, config)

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


