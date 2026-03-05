"""Core MITM HTTP forward proxy.

Always-on transparent proxy that sits between every container and the
network.  For ``internet=False`` profiles it enforces a domain/path
allowlist; for ``internet=True`` profiles it passes traffic through
transparently while still applying capability-based credential injection
on matching domains.

Container setup (CA cert, env vars) is handled directly by
``session.py``'s ``run_session`` — the proxy is not a capability.

Submodules
----------
- ``ca`` — Ephemeral Certificate Authority for MITM TLS interception
- ``allowlist`` — Request allowlist checking and anti-smuggling validation
- ``relay`` — MITM relay loop, HTTP forwarding, and response streaming
- ``handlers`` — CONNECT and plain-HTTP proxy request handlers
"""

from __future__ import annotations

from foreman.proxy.allowlist import match_rule
from foreman.proxy.ca import CA_CONTAINER_PATH, CertificateAuthority, get_ca
from foreman.proxy.handlers import (
    handle_connect,
    handle_plain_http_proxy,
)
from foreman.proxy.rulesets_utils import resolve_rulesets

__all__ = [
    "CA_CONTAINER_PATH",
    "CertificateAuthority",
    "get_ca",
    "handle_connect",
    "handle_plain_http_proxy",
    "match_rule",
    "resolve_rulesets",
]
