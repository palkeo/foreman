"""Incus instance lifecycle management via subprocess."""

from __future__ import annotations

import json
import logging
import secrets
import subprocess
import tempfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)


class IncusError(Exception):
    """Raised when an Incus CLI command fails."""

    def __init__(self, command: list[str], stderr: str) -> None:
        self.command = command
        self.stderr = stderr
        super().__init__(f"Incus command failed: {' '.join(command)}\n{stderr}")


def _run(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    """Run an incus command and raise IncusError on failure."""
    result = subprocess.run(args, capture_output=True, text=True, **kwargs)
    if result.returncode != 0:
        raise IncusError(args, result.stderr)
    return result


def generate_instance_name() -> str:
    """Generate a random instance name like 'foreman-a1b2c3d4e5f6'."""
    name = f"foreman-{secrets.token_hex(6)}"
    return name


def create_instance(template: str, name: str) -> None:
    """Copy a template as an ephemeral instance."""
    logger.debug("Creating ephemeral instance %s from %s", name, template)
    _run(["incus", "copy", template, name, "--ephemeral"])


def start_instance(name: str) -> None:
    """Start an instance."""
    logger.debug("Starting instance %s", name)
    _run(["incus", "start", name])


def is_vm(name: str) -> bool:
    """Check if an instance is a virtual machine (vs container)."""
    result = _run(["incus", "query", f"/1.0/instances/{name}"])
    data = json.loads(result.stdout)
    return data.get("type") == "virtual-machine"


def wait_for_agent(name: str, timeout: int) -> None:
    """Poll until the container agent is ready.

    Repeatedly runs `incus exec <name> -- true` until it succeeds
    or the timeout is reached.

    Raises:
        TimeoutError: If the agent doesn't become ready in time.
    """
    logger.debug("Waiting for agent in %s (timeout=%ds)", name, timeout)
    deadline = time.monotonic() + timeout
    while True:
        result = subprocess.run(
            ["incus", "exec", name, "--", "true"],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            logger.debug("Agent ready in %s", name)
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Container {name} agent not ready after {timeout}s")
        time.sleep(1)


def wait_for_network(name: str, timeout: int) -> None:
    """Poll until the container has a default IPv4 route (DHCP complete).

    Raises:
        TimeoutError: If the network doesn't come up in time.
    """
    logger.debug("Waiting for network in %s (timeout=%ds)", name, timeout)
    deadline = time.monotonic() + timeout
    while True:
        result = subprocess.run(
            ["incus", "exec", name, "--", "ip", "route", "show", "default"],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0 and result.stdout.strip():
            logger.debug("Network ready in %s", name)
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Container {name} network not ready after {timeout}s")
        time.sleep(0.5)


def push_file(
    name: str, local_path: Path, remote_path: str, *, mode: str | None = None
) -> None:
    """Push a local file into a container."""
    logger.debug("Pushing %s to %s:%s", local_path, name, remote_path)
    cmd = ["incus", "file", "push", str(local_path), f"{name}{remote_path}"]
    if mode:
        cmd += ["--mode", mode]
    _run(cmd)


def pull_file(
    name: str, remote_path: str, local_path: Path, *, timeout: int = 30
) -> None:
    """Pull a file from a container to the local filesystem."""
    logger.debug("Pulling %s:%s to %s", name, remote_path, local_path)
    cmd = ["incus", "file", "pull", f"{name}{remote_path}", str(local_path)]
    _run(cmd, timeout=timeout)


def pull_bytes(
    name: str, remote_path: str, *, max_size: int = 50 * 1024 * 1024
) -> bytes:
    """Pull a file from a container and return its contents as bytes.

    Uses ``incus exec -- cat`` so the data stays in memory without a temp file.
    Reads in chunks and aborts early if the file exceeds *max_size*.

    Raises:
        IncusError: If the command fails.
        ValueError: If the file exceeds *max_size* bytes.
    """
    cmd = ["incus", "exec", name, "--", "cat", remote_path]
    logger.debug("Pulling bytes from %s:%s (max %d)", name, remote_path, max_size)
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as proc:
        buf = bytearray()
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read(65_536)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_size:
                proc.kill()
                proc.wait()
                raise ValueError(
                    f"File {remote_path} is >{max_size} bytes, exceeds limit"
                )
        proc.wait(timeout=60)
        if proc.returncode != 0:
            raise IncusError(cmd, "")
        return bytes(buf)


def push_bytes(
    name: str,
    data: bytes,
    remote_path: str,
    *,
    mode: str = "0644",
    uid: int = -1,
    gid: int = -1,
) -> None:
    """Push raw bytes into an instance file.

    Uses ``incus file push``.  Works on stopped or running containers,
    but only on running VMs (stopped VMs have no agent to receive files).

    When *uid*/*gid* are not specified, ``incus file push`` copies the source
    file's ownership into the container.  Because :func:`push_bytes` writes to
    a tempfile created by the calling process, the file ends up owned by that
    process's uid (typically root).  Pass explicit *uid*/*gid* for files that
    must be readable by a non-root user inside the container.
    """
    logger.debug("Pushing %d bytes to %s:%s", len(data), name, remote_path)
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(data)
        tmp_path = Path(f.name)
    cmd = [
        "incus",
        "file",
        "push",
        "--create-dirs",
        "--mode",
        mode,
    ]
    if uid >= 0:
        cmd += ["--uid", str(uid)]
    if gid >= 0:
        cmd += ["--gid", str(gid)]
    cmd += [str(tmp_path), f"{name}{remote_path}"]
    try:
        _run(cmd)
    finally:
        tmp_path.unlink(missing_ok=True)


def exec_command(
    name: str,
    command: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: int | None = None,
    user: int | None = None,
    stdin: str | None = None,
) -> subprocess.CompletedProcess:
    """Execute a command inside a container.

    Args:
        name: Container name.
        command: Command and arguments to run.
        env: Environment variables to set via --env flags.
        timeout: Max seconds before killing the process.
        user: UID to run as (--user flag). Runs as root if None.
        stdin: Text to pipe to the command's stdin.

    Returns:
        CompletedProcess with stdout/stderr.
    """
    args = ["incus", "exec", name]
    if env:
        for key, value in env.items():
            args.extend(["--env", f"{key}={value}"])
    if user is not None:
        args.extend(["--user", str(user)])
    args.append("--")
    args.extend(command)

    logger.debug("Executing in %s: %s (timeout=%s)", name, command, timeout)
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        input=stdin,
    )


def stop_instance(name: str) -> None:
    """Force-stop an instance without removing it."""
    logger.debug("Stopping instance %s", name)
    _run(["incus", "stop", name, "--force"])


def delete_instance(name: str) -> None:
    """Force-stop and remove an instance."""
    logger.debug("Deleting instance %s", name)
    _run(["incus", "delete", name, "--force"])


def instance_exists(name: str) -> bool:
    """Check if an instance exists."""
    result = subprocess.run(
        ["incus", "info", name],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


# -- Bridge / network isolation ------------------------------------------------


def get_template_bridge(template: str) -> str:
    """Discover the bridge network from a template container's effective config.

    Checks instance-level devices first, then falls back to profile devices.
    """
    # First try instance-level devices
    result = _run(["incus", "config", "device", "show", template])
    devices = _parse_yaml_devices(result.stdout)
    network = _find_network_in_devices(devices)
    if network:
        logger.debug("Template %s uses bridge %s (instance device)", template, network)
        return network

    # Fall back to profile devices (e.g. "default" profile)
    result = _run(["incus", "config", "show", template])
    profiles = _parse_yaml_list(result.stdout, "profiles")

    for profile_name in profiles:
        result = _run(["incus", "profile", "show", profile_name])
        profile_devices = _parse_yaml_devices(result.stdout)
        network = _find_network_in_devices(profile_devices)
        if network:
            logger.debug(
                "Template %s uses bridge %s (from profile %s)",
                template,
                network,
                profile_name,
            )
            return network

    raise IncusError(
        ["incus", "config", "device", "show", template],
        "No network device found on template container or its profiles",
    )


def _parse_yaml_devices(text: str) -> dict[str, dict[str, str]]:
    """Parse the devices section from incus YAML output.

    Handles the two-level indent structure that incus uses:
      devices:
        eth0:
          network: incusbr0
          type: nic
    Also handles the empty form: ``devices: {}`` or ``{}``.
    """
    devices: dict[str, dict[str, str]] = {}
    current_device: str | None = None
    in_devices = False

    for line in text.splitlines():
        if line.startswith("devices:"):
            in_devices = True
            rest = line[len("devices:") :].strip()
            if rest == "{}":
                break
            continue
        if not in_devices:
            # Top-level output from "config device show" is already
            # at the device level (no "devices:" wrapper).
            # Detect top-level device names (no leading whitespace, ends with ':').
            stripped = line.rstrip()
            if stripped and not stripped.startswith(" ") and stripped.endswith(":"):
                current_device = stripped[:-1]
                devices[current_device] = {}
                continue
            if current_device and line.startswith("  ") and ":" in line:
                key, _, val = line.strip().partition(":")
                devices[current_device][key.strip()] = val.strip()
            continue
        # Inside "devices:" section
        if line and not line.startswith(" "):
            break
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        if indent == 2 and stripped.endswith(":"):
            current_device = stripped[:-1]
            devices[current_device] = {}
        elif indent == 4 and current_device and ":" in stripped:
            key, _, val = stripped.partition(":")
            devices[current_device][key.strip()] = val.strip()

    # Handle bare "{}" output (empty devices from config device show)
    if not devices and text.strip() == "{}":
        return {}
    return devices


def _parse_yaml_list(text: str, key: str) -> list[str]:
    """Parse a simple YAML list under *key* from incus output.

    Example::
        profiles:
        - default
    """
    items: list[str] = []
    in_section = False
    for line in text.splitlines():
        if line.startswith(f"{key}:"):
            in_section = True
            continue
        if in_section:
            if line.startswith("- "):
                items.append(line[2:].strip())
            else:
                break
    return items


def _find_network_in_devices(devices: dict[str, dict[str, str]]) -> str:
    """Find the network name from a devices dict."""
    eth0 = devices.get("eth0", {})
    network = eth0.get("network", "")
    if network:
        return network
    for dev in devices.values():
        if isinstance(dev, dict) and "network" in dev:
            return dev["network"]
    return ""


def get_bridge_ip(bridge: str) -> str:
    """Get the host-side IP address of an Incus bridge network.

    Runs `incus network get <bridge> ipv4.address` and strips the CIDR mask.
    """
    result = _run(["incus", "network", "get", bridge, "ipv4.address"])
    addr = result.stdout.strip()
    # Strip CIDR mask (e.g., "10.123.20.1/24" → "10.123.20.1")
    ip = addr.split("/")[0]
    logger.debug("Bridge %s has IP %s", bridge, ip)
    return ip


def ensure_profile_acl(profile_key: str, bridge: str) -> str:
    """Idempotent: create a per-profile ACL that allows egress to the bridge IP.

    ACL name: foreman-<profile_key>-<bridge>

    Each profile gets its own ACL so that capability-specific egress
    rules are scoped to that profile only — containers from other
    profiles on the same bridge are not affected.  All containers
    from the same profile share one ACL (same capabilities).

    Only an explicit allow rule is needed — Incus automatically rejects
    unmatched traffic when an ACL is applied to a NIC.

    NOTE: the ACL alone does NOT block DNS because Incus injects
    auto-accept rules for bridge DNS (port 53) before ACL rules.
    Call block_dns() after the container starts to close that gap.

    Returns the ACL name for use with :func:`add_acl_egress_rule` and
    :func:`restrict_network`.
    """
    bridge_ip = get_bridge_ip(bridge)
    acl_name = f"foreman-{profile_key}-{bridge}"

    check = subprocess.run(
        ["incus", "network", "acl", "show", acl_name],
        capture_output=True,
        text=True,
    )
    if check.returncode != 0:
        logger.info("Creating network ACL %s", acl_name)
        _run(["incus", "network", "acl", "create", acl_name])
    else:
        logger.debug("Network ACL %s already exists", acl_name)

    # Ensure the bridge IP rule is present.
    # `incus network acl show` outputs YAML (key: value), not key=value.
    result = _run(["incus", "network", "acl", "show", acl_name])
    if f"destination: {bridge_ip}/32" not in result.stdout:
        _run(
            [
                "incus",
                "network",
                "acl",
                "rule",
                "add",
                acl_name,
                "egress",
                "action=allow",
                f"destination={bridge_ip}/32",
            ]
        )

    return acl_name


def add_acl_egress_rule(acl_name: str, destination: str, port: int) -> None:
    """Add a TCP egress rule to a profile's ACL (idempotent).

    Allows the container to reach *destination* (IP) on *port* directly,
    bypassing the MITM proxy.

    *acl_name* is the per-profile ACL returned by
    :func:`ensure_profile_acl`.
    """
    # Check if the rule already exists by listing existing egress rules.
    # `incus network acl show` outputs YAML (key: value), not key=value.
    # Incus serialises port numbers as double-quoted strings in YAML
    # (e.g. `destination_port: "8545"`).
    result = _run(["incus", "network", "acl", "show", acl_name])
    rule_spec = f"destination: {destination}/32"
    port_spec = f'destination_port: "{port}"'
    if rule_spec in result.stdout and port_spec in result.stdout:
        logger.debug(
            "ACL %s already has egress rule for %s:%d",
            acl_name,
            destination,
            port,
        )
        return

    logger.info(
        "Adding ACL egress rule: %s -> %s:%d/tcp",
        acl_name,
        destination,
        port,
    )
    _run(
        [
            "incus",
            "network",
            "acl",
            "rule",
            "add",
            acl_name,
            "egress",
            "action=allow",
            "protocol=tcp",
            f"destination={destination}/32",
            f"destination_port={port}",
        ]
    )


def restrict_network(name: str, acl_name: str) -> None:
    """Apply an ACL to a container's eth0 device.

    *acl_name* is the per-profile ACL returned by
    :func:`ensure_profile_acl`.

    Must be called after start_container and wait_for_network so that
    DHCP completes first.  When an ACL is active, Incus generates an
    OUTPUT chain that drops all bridge→container traffic except
    established/related, ARP, and IPv6 NDP.  DHCP Offers from dnsmasq
    don't match any of those (the Offer has different src/dst than the
    Discovery, so conntrack doesn't link them), so they get dropped and
    the container never obtains an IPv4 address.
    """
    logger.debug("Applying ACL %s to %s", acl_name, name)
    _run(
        [
            "incus",
            "config",
            "device",
            "set",
            name,
            "eth0",
            f"security.acls={acl_name}",
        ]
    )


def harden_nic(name: str) -> None:
    """Apply bridged NIC security to a container's eth0 device.

    Enables MAC, IPv4, and IPv6 filtering to prevent the container from
    spoofing another instance's addresses on the bridge.

    See https://linuxcontainers.org/incus/docs/main/explanation/security/#bridged-nic-security

    Must be called after create_instance but before start_instance.
    """
    logger.debug("Applying NIC security filters to %s", name)
    _run(
        [
            "incus",
            "config",
            "device",
            "override",
            name,
            "eth0",
            "security.mac_filtering=true",
            "security.ipv4_filtering=true",
            "security.ipv6_filtering=true",
        ]
    )


def add_disk_device(
    name: str,
    device_name: str,
    source: str,
    path: str,
    *,
    readonly: bool = False,
) -> None:
    """Add a disk device to a container (e.g. bind-mount a host directory)."""
    logger.debug(
        "Adding disk device %s to %s: %s -> %s", device_name, name, source, path
    )
    cmd = [
        "incus",
        "config",
        "device",
        "add",
        name,
        device_name,
        "disk",
        f"source={source}",
        f"path={path}",
    ]
    if readonly:
        cmd.append("readonly=true")
    _run(cmd)


def add_unix_char_device(
    name: str,
    device_name: str,
    source: str,
) -> None:
    """Add a unix-char device to a container (e.g. /dev/kvm passthrough).

    Args:
        name: Container name.
        device_name: Incus device name (e.g. "kvm").
        source: Host device path (e.g. "/dev/kvm").
    """
    logger.debug("Adding unix-char device %s to %s: %s", device_name, name, source)
    _run(
        [
            "incus",
            "config",
            "device",
            "add",
            name,
            device_name,
            "unix-char",
            f"source={source}",
        ]
    )


def block_dns(name: str) -> None:
    """Block DNS (port 53) in the container's nftables input chain.

    Incus auto-generates accept rules for DNS to the bridge before any ACL
    rules, so ACL-level reject/drop for port 53 is never reached.  We work
    around this by inserting drop rules at the very top of the per-container
    input chain via the nft JSON API (chain names contain dots, which the
    nft CLI cannot quote).

    Must be called after the container is started and has a veth interface.
    """
    # Discover host veth interface from instance state
    result = _run(["incus", "query", f"/1.0/instances/{name}/state"])
    state = json.loads(result.stdout)
    try:
        (network,) = [
            network
            for guest_iface, network in state["network"].items()
            if guest_iface != "lo"
        ]
    except ValueError as err:
        raise IncusError(
            ["incus", "query", f"/1.0/instances/{name}/state"],
            f"Expected exactly 1 non-lo interface, got: {list(state['network'])}",
        ) from err
    host_iface = network["host_name"]

    chain = f"in.{name}.eth0"
    logger.debug("Inserting DNS drop rules in chain %s (iface %s)", chain, host_iface)

    for proto in ("udp", "tcp"):
        nft_cmd = json.dumps(
            {
                "nftables": [
                    {
                        "insert": {
                            "rule": {
                                "family": "bridge",
                                "table": "incus",
                                "chain": chain,
                                "expr": [
                                    {
                                        "match": {
                                            "left": {"meta": {"key": "iifname"}},
                                            "right": host_iface,
                                            "op": "==",
                                        }
                                    },
                                    {
                                        "match": {
                                            "left": {
                                                "payload": {
                                                    "protocol": proto,
                                                    "field": "dport",
                                                }
                                            },
                                            "right": 53,
                                            "op": "==",
                                        }
                                    },
                                    {"drop": {}},
                                ],
                            }
                        }
                    }
                ]
            }
        )
        nft_result = subprocess.run(
            ["sudo", "nft", "-j", nft_cmd],
            capture_output=True,
            text=True,
        )
        if nft_result.returncode != 0:
            raise IncusError(
                ["sudo", "nft", "-j", "..."],
                f"Failed to insert DNS drop rule ({proto}): {nft_result.stderr}",
            )
