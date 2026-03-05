"""Integration test: verify bridged NIC security enforcement.

Actively attempts address spoofing from inside containers and verifies
the bridge drops spoofed traffic when harden_nic is applied, and allows
it when not hardened.

Requires:
- Incus installed and accessible.
- A stopped container named 'foreman-template-anthropic'.

Does NOT require an Anthropic API key (no LLM agent needed).
"""

from __future__ import annotations

import subprocess
import time

import pytest

from foreman import incus

TEMPLATE_NAME = "foreman-template-anthropic"


@pytest.fixture(params=[True, False], ids=["hardened", "unhardened"])
def container(request):
    """Create and start a container, optionally with NIC hardening."""
    name = incus.generate_instance_name()
    incus.create_instance(TEMPLATE_NAME, name)
    if request.param:
        incus.harden_nic(name)
    incus.start_instance(name)
    incus.wait_for_agent(name, timeout=60)
    incus.wait_for_network(name, timeout=30)
    yield name, request.param
    incus.delete_instance(name)


def _exec(name: str, cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return incus.exec_command(name, cmd, timeout=10, **kwargs)


def _get_gateway(name: str) -> str:
    result = _exec(name, ["ip", "route", "show", "default"])
    assert result.returncode == 0, f"No default route: {result.stderr}"
    return result.stdout.split()[2]


class TestNicHardening:
    def test_legitimate_traffic_works(self, container):
        """Normal traffic from the real IP always works."""
        name, _hardened = container
        gateway = _get_gateway(name)
        result = _exec(name, ["ping", "-c", "1", "-W", "3", gateway])
        assert result.returncode == 0, f"Legitimate ping failed: {result.stderr}"

    def test_ipv4_spoofed_traffic(self, container):
        """Spoofed IPv4 is blocked when hardened, allowed when not."""
        name, hardened = container
        gateway = _get_gateway(name)

        # Pick a fake IP on the same subnet as the gateway so the round-trip
        # would normally work (gateway can ARP for it).  With ipv4_filtering
        # the bridge drops outbound packets whose source IP isn't the
        # DHCP-assigned address.
        gw_parts = gateway.rsplit(".", 1)
        fake_ip = f"{gw_parts[0]}.254"

        add_result = _exec(name, ["ip", "addr", "add", f"{fake_ip}/24", "dev", "eth0"])
        assert add_result.returncode == 0, f"Could not add fake IP: {add_result.stderr}"

        result = _exec(name, ["ping", "-c", "1", "-W", "3", "-I", fake_ip, gateway])

        if hardened:
            assert result.returncode != 0, (
                "Spoofed IPv4 ping succeeded — ipv4_filtering is NOT enforced!"
            )
        else:
            assert result.returncode == 0, (
                "Spoofed IPv4 ping failed without hardening — test setup broken"
            )

    def test_mac_spoofed_traffic(self, container):
        """Spoofed MAC is blocked when hardened, allowed when not."""
        name, hardened = container
        gateway = _get_gateway(name)
        fake_mac = "00:de:ad:be:ef:00"

        _exec(name, ["ip", "link", "set", "eth0", "down"])
        change_result = _exec(name, ["ip", "link", "set", "eth0", "address", fake_mac])
        _exec(name, ["ip", "link", "set", "eth0", "up"])

        if change_result.returncode != 0:
            pytest.skip(
                f"Container cannot change MAC (likely missing CAP_NET_ADMIN): "
                f"{change_result.stderr}"
            )

        time.sleep(2)

        result = _exec(name, ["ping", "-c", "1", "-W", "3", gateway])

        if hardened:
            assert result.returncode != 0, (
                "Ping with spoofed MAC succeeded — mac_filtering is NOT enforced!"
            )
        else:
            assert result.returncode == 0, (
                "Ping with spoofed MAC failed without hardening — test setup broken"
            )
