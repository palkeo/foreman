"""Integration test: allow_egress capability (direct network access via ACL).

Verifies that containers with an ``allow_egress`` capability can reach
the specified endpoint directly, while containers without it cannot.

We start a TCP listener on the VM's non-bridge IP (e.g. enp5s0) and
verify connectivity from inside the container.  The Incus restricted
ACL only allows the bridge IP by default, so traffic to the non-bridge
IP is blocked unless an ACL egress rule is explicitly added.

Requires:
- Incus installed and accessible.
- A stopped container named 'foreman-template-anthropic'.
"""

from __future__ import annotations

import contextlib
import socket
import threading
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


def _get_non_bridge_ip() -> str:
    """Return the VM's routable non-bridge IP (e.g. enp5s0).

    The restricted ACL only whitelists the Incus bridge IP by default.
    Traffic to this IP is blocked unless an allow_egress rule is added,
    making it ideal for testing ACL behaviour.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        # connect() on a UDP socket doesn't send anything — it just
        # selects the local IP the OS would use to reach the target.
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]


@contextlib.contextmanager
def _tcp_listener():
    """Context manager that runs a TCP server accepting connections.

    Yields (host, port) — the non-bridge IP and random port.  The
    server replies ``OK\\n`` to any connection and then closes it.
    """
    host = _get_non_bridge_ip()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", 0))
    sock.listen(5)
    sock.settimeout(60)
    port = sock.getsockname()[1]

    def _accept_loop():
        while True:
            try:
                conn, _addr = sock.accept()
                conn.sendall(b"OK\n")
                conn.close()
            except OSError:
                break

    thread = threading.Thread(target=_accept_loop, daemon=True)
    thread.start()
    try:
        yield host, port
    finally:
        sock.close()



@pytest.mark.parametrize(
    ("has_capability", "expected_reachable"),
    [
        pytest.param(True, True, id="egress-allowed"),
        pytest.param(False, False, id="egress-blocked"),
    ],
)
def test_allow_egress(has_capability, expected_reachable):
    """Verify allow_egress ACL rules grant or deny direct TCP access.

    Starts a TCP listener on the VM's non-bridge IP and checks
    whether a restricted container can reach it.
    """
    with _tcp_listener() as (target_host, target_port):
        integration = FakeIntegration()
        session_manager = SessionManager()

        api_server = start_api_server(session_manager, 0)
        api_port = api_server.server_address[1]

        container_name = None
        try:
            capabilities = {}
            if has_capability:
                capabilities["test-node"] = {
                    "type": "allow_egress",
                    "allows": [(target_host, target_port)],
                    "prompt": "Test TCP endpoint.",
                }

            profile = ProfileConfig(
                template=TEMPLATE_NAME,
                internet=False,
                max_runtime=30,
                capabilities=capabilities,
            )
            config = Config(
                profiles={"test": profile},
                integrations=[],
                incus=IncusConfig(timeout=60),
                server=ServerConfig(port=api_port),
            )
            session = Session(
                name="test-egress",
                key=("test",),
                reply_handle=None,
                integration=integration,
                profile=profile,
                audit_log=MagicMock(),
            )
            session_manager.register(session)
            container_name = session.container_name

            setup_instance(session, config)

            # Try TCP connectivity from inside the container.
            # Uses bash /dev/tcp which doesn't require any extra tools.
            reachable = False
            for _ in range(3):
                result = incus.exec_command(
                    container_name,
                    [
                        "bash",
                        "-c",
                        f"timeout 2 bash -c '"
                        f"echo > /dev/tcp/{target_host}/{target_port}'",
                    ],
                    timeout=10,
                )
                reachable = result.returncode == 0
                if reachable or not expected_reachable:
                    break
                time.sleep(1)

            assert reachable == expected_reachable, (
                f"Expected TCP to {target_host}:{target_port} "
                f"{'reachable' if expected_reachable else 'blocked'}, "
                f"got returncode={result.returncode}"
            )

        finally:
            if container_name:
                with contextlib.suppress(Exception):
                    incus.delete_instance(container_name)
            api_server.shutdown()
