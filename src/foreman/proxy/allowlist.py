"""Allowlist checking and request validation for the HTTP proxy."""

from __future__ import annotations

import ipaddress
import logging
import socket
from typing import TYPE_CHECKING

from foreman.proxy.rulesets_utils import maybe_reload_rules

if TYPE_CHECKING:
    from foreman.config import HttpProxyConfig, HttpProxyRule

logger = logging.getLogger(__name__)


def match_rule(
    config: HttpProxyConfig,
    domain: str,
    method: str,
    path: str,
) -> HttpProxyRule | None:
    """Return the first matching rule, or None if no rule matches.

    Callers can inspect per-rule fields (e.g. ``extra_headers``).
    """
    maybe_reload_rules(config)
    for rule in config.rules:
        assert rule.domain_compiled is not None
        if not rule.domain_compiled.fullmatch(domain):
            continue
        if not rule.path_regex_compiled.fullmatch(path):
            logger.debug(
                "Domain %s: path %s doesn't match %s", domain, path, rule.path_regex
            )
            continue
        if rule.methods and method.upper() not in rule.methods:
            logger.debug(
                "Domain %s: method %s isn't in %s", domain, method, rule.methods
            )
            continue
        return rule
    return None


def validate_tunnel_request(
    method: str,
    path: str,
    headers: list[tuple[str, str]],
    connect_host: str,
) -> str | None:
    """Validate an HTTP request inside a CONNECT tunnel.

    Returns None if the request is safe, or an error message string
    if it should be rejected.  Checks for common HTTP request smuggling
    vectors:

    1. Absolute-form URIs (could smuggle a different host)
    2. Duplicate or mismatched Host headers
    3. Transfer-Encoding (we only support Content-Length framing)
    4. Duplicate Content-Length headers
    """
    # 1. Reject absolute-form URIs.  Inside a CONNECT tunnel the path
    #    must be origin-form ("/...").  Absolute-form could smuggle a
    #    different host past our allowlist.
    if path.startswith(("http://", "https://")):
        return "Absolute-form URIs not allowed in CONNECT tunnel"

    # Classify headers in a single pass
    host_values: list[str] = []
    cl_values: list[str] = []
    has_transfer_encoding = False
    te_value = ""
    for k, v in headers:
        lk = k.lower()
        if lk == "host":
            host_values.append(v.split(":")[0])
        elif lk == "content-length":
            cl_values.append(v.strip())
        elif lk == "transfer-encoding":
            has_transfer_encoding = True
            te_value = v

    # 2. Require exactly one Host header matching the CONNECT target.
    if len(host_values) > 1:
        return f"Duplicate Host headers: {host_values}"
    req_host = host_values[0] if host_values else ""
    if req_host and req_host != connect_host:
        return f"Host header {req_host} does not match CONNECT target {connect_host}"

    # 3. Reject Transfer-Encoding entirely.  We only support
    #    Content-Length for body framing.  Allowing chunked encoding
    #    opens CL/TE and TE/CL smuggling vectors.
    if has_transfer_encoding:
        return f"Transfer-Encoding not supported (got: {te_value})"

    # 4. Reject duplicate Content-Length headers.
    if len(cl_values) > 1:
        return f"Duplicate Content-Length headers: {cl_values}"

    return None


# ---------------------------------------------------------------------------
# DNS resolution and private IP blocking
# ---------------------------------------------------------------------------


class HostResolutionError(Exception):
    """DNS resolution failed for a hostname."""


def is_private_ip(addr: str) -> bool:
    """Return True if *addr* is a non-globally-routable IP address.

    Covers loopback (127.x, ::1), RFC 1918 private ranges (10.x,
    172.16-31.x, 192.168.x), link-local (169.254.x, fe80::/10),
    ULA (fc00::/7), multicast, and other reserved ranges.

    *addr* must be a valid IP address string (as returned by
    ``resolve_host``).  Raises ``ValueError`` otherwise.
    """
    ip = ipaddress.ip_address(addr)
    return not ip.is_global or ip.is_multicast


def resolve_host(host: str) -> set[str]:
    """Resolve *host* to a set of IP addresses.

    IP literals (v4 or bracket-wrapped v6) return a single-element set
    with brackets stripped.  Domain names are resolved via DNS and may
    return multiple addresses (e.g. IPv6 + IPv4).

    Raises ``HostResolutionError`` if DNS resolution fails.
    """
    try:
        clean = host.strip("[]")
        ipaddress.ip_address(clean)
        return {clean}
    except ValueError:
        pass

    try:
        # type=SOCK_STREAM filters to TCP entries — without it, getaddrinfo
        # returns one entry per (type, proto) combination (TCP, UDP, raw…)
        # for the same IP, and we'd just be discarding the duplicates.
        results = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise HostResolutionError(f"{host} could not be resolved") from exc

    if not results:
        raise HostResolutionError(f"{host} could not be resolved")

    return {sockaddr[0] for _fam, _type, _proto, _canon, sockaddr in results}
