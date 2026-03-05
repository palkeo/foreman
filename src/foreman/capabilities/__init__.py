"""Capability abstraction for container setup, API routing, and proxy.

Each capability is a self-contained module that can hook into the session
lifecycle in three ways:

1. **Container setup** — ``env_vars()``, ``pre_start_container()``,
   ``post_start_container()``, ``prompt_notes()`` configure the
   container environment, push files, and inject agent instructions.

2. **Direct API routes** (``api_routes`` / ``handle_api``) — For tools
   inside the container that cannot use ``HTTP_PROXY`` and need to talk
   directly to ``http://<bridge_ip>:<port>/<prefix>/...``.  The foreman
   HTTP server dispatches matching requests to the capability's
   ``handle_api()`` method.  Most capabilities do *not* need this;
   prefer transparent proxy handling when possible.

3. **Transparent proxy handler** (``matches`` / ``forward_request`` /
   ``relay_response``) — For services
   reached via the always-on ``HTTP_PROXY``/``HTTPS_PROXY``.  The MITM
   relay intercepts traffic, asks each capability ``matches(host, method,
   path)`` to find the handler, then calls the capability's methods to
   inject credentials, log requests, and inspect responses.  Capability-
   matched requests are implicitly allowed (no ruleset needed).  This is
   the preferred path: tools inside the container use real hostnames
   transparently.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from foreman.config import Config, ProfileConfig
    from foreman.session import Session


@dataclass(frozen=True)
class SetupContext:
    """Everything a capability needs during container setup."""

    bridge_ip: str
    session: Session
    config: Config


@dataclass(frozen=True)
class APIRoute:
    """Declares an HTTP route handled by a capability."""

    methods: frozenset[str]  # {"GET", "POST", ...}
    prefix: str | None = None  # e.g. "/api/" — matched with startswith
    pattern: re.Pattern[str] | None = None  # matched with re.match

    def matches(self, path: str) -> bool:
        if self.prefix and path.startswith(self.prefix):
            return True
        return bool(self.pattern and self.pattern.match(path))


@dataclass
class RequestContext:
    """Context for a proxied request, passed to capability handler methods.

    The relay creates this and passes it to the capability's forward_request()
    and relay_response() methods. The capability can modify headers, log, etc.
    """

    session: Any  # Session object
    method: str
    path: str
    headers: dict[str, str]  # mutable dict of request headers (lowercase keys)
    body: bytes
    host: str
    port: int
    # Set by the relay before forwarding.  When the relay resolves DNS
    # itself (no upstream proxy), it stores the IPs here so the TCP
    # connection is pinned to the exact addresses that were checked for
    # private-IP blocking (closing the DNS-rebinding TOCTOU window).
    # Multiple addresses are tried in order (like socket.create_connection).
    resolved_addrs: set[str] | None = None
    # Set by the relay right before conn.request().  Capabilities read
    # this in relay_response() to compute upstream round-trip time.
    upstream_start: float = 0.0


class Capability:
    """Base class for capabilities.

    Subclasses override only the methods they need.
    """

    name: str = ""

    # --- container setup ---

    def env_vars(self, ctx: SetupContext) -> dict[str, str]:
        """Return environment variables to set in the container."""
        return {}

    def pre_start_container(self, ctx: SetupContext) -> None:
        """Perform container setup (add devices, etc.)."""

    def post_start_container(self, ctx: SetupContext) -> None:
        """Perform setup after the container has started (push files, exec commands)."""

    def prompt_notes(self) -> str:
        """Return extra prompt notes for the agent."""
        return ""

    def on_session_end(self, ctx: SetupContext) -> None:
        """Called during session teardown, before the container is destroyed.

        Override to pull files from the container, persist state, etc.
        The container is still alive at this point.
        """

    def rewrite_outgoing(self, body: str, *, proxy_base: str) -> str:
        """Rewrite outgoing message body (e.g. replace proxy URLs)."""
        return body

    # --- Direct API routes (bridge IP) ---
    #
    # For tools that cannot use HTTP_PROXY and must connect directly to
    # http://<bridge_ip>:<port>/<prefix>/...  The foreman HTTP server
    # dispatches matching requests here.  Most capabilities should use
    # the transparent proxy interface below instead.

    @classmethod
    def api_routes(cls) -> list[APIRoute]:
        """Declare HTTP routes this capability handles on the bridge server."""
        return []

    @classmethod
    def handle_api(cls, handler: Any, method: str, path: str, query: str) -> None:
        """Handle a direct API request routed to this capability."""

    # --- Transparent proxy handler (HTTP_PROXY MITM interception) ---
    #
    # The always-on MITM proxy intercepts traffic via HTTP_PROXY.  For
    # each request, the relay asks each session capability ``matches()``
    # to find a handler.  If a capability matches, the request is
    # implicitly allowed (no ruleset needed) and the capability's
    # forward_request / relay_response hooks are called.

    def matches(
        self,
        host: str,
        method: str,
        path: str,
    ) -> bool:
        """Check if this capability handles requests to the given target.

        Called by the proxy relay to find the handling capability.
        Always called with the full request (method + path) — the
        CONNECT handler defers filtering to the MITM relay where the
        decrypted request is visible.

        Returns True if this capability should handle the request.
        The default implementation returns False (no proxy handling).
        """
        return False

    def forward_request(self, ctx: RequestContext) -> bool:
        """Called before forwarding a request through the MITM proxy.

        Override to inject authentication headers, rewrite paths, etc.
        The default implementation does nothing (transparent proxy).
        After this returns, the relay forwards the request upstream
        using all fields on *ctx* (method, path, headers, body, host,
        port) — any field can be modified.

        Returns whether the response should be buffered in memory so
        that ``relay_response`` receives the full body.  When False
        (the default), the response is streamed and ``relay_response``
        gets ``None`` for the body argument.
        """
        return False

    def relay_response(
        self,
        ctx: RequestContext,
        status: int,
        response_body: bytes | None,
        response_bytes: int,
    ) -> None:
        """Called after the response has been relayed to the client.

        Override to log response details, parse LLM outputs, etc.
        *response_body* is None when the response was streamed (not
        buffered); *response_bytes* always contains the size.
        The default implementation does nothing.
        """

    # --- Network access (bypass proxy) ---

    def network_allows(self) -> list[tuple[str, int]]:
        """Return ``(host, port)`` pairs that need direct network access.

        Called by ``session.py`` after ``restrict_network()`` to add
        ACL egress rules granting the container direct TCP access to
        these endpoints (bypassing the MITM proxy).  Only relevant
        for ``internet=False`` profiles.

        The default implementation returns an empty list.
        """
        return []


def _validate_routes(cap_types: list[type[Capability]]) -> None:
    """Check that no two capabilities register overlapping route prefixes."""
    prefixes: list[tuple[str, str]] = []
    for cls in cap_types:
        for route in cls.api_routes():
            if route.prefix:
                prefixes.append((route.prefix, cls.name))
    for i, (p1, n1) in enumerate(prefixes):
        for p2, n2 in prefixes[i + 1 :]:
            if p1.startswith(p2) or p2.startswith(p1):
                msg = f"Overlapping route prefixes: {n1} ({p1}) and {n2} ({p2})"
                raise ValueError(msg)


def _get_capability_types() -> dict[str, type[Capability]]:
    """Return the registry mapping type names to capability classes."""
    from foreman.capabilities.allow_egress import AllowEgressCapability
    from foreman.capabilities.anthropic import AnthropicCapability
    from foreman.capabilities.auth_proxy import AuthProxyCapability
    from foreman.capabilities.memory import MemoryCapability
    from foreman.capabilities.openai import OpenAICapability
    from foreman.capabilities.forgejo import ForgejoCapability

    return {
        "anthropic": AnthropicCapability,
        "auth_proxy": AuthProxyCapability,
        "allow_egress": AllowEgressCapability,
        "memory": MemoryCapability,
        "openai": OpenAICapability,
        "forgejo": ForgejoCapability,
    }


def build_capabilities(profile: ProfileConfig, config: Config) -> list[Capability]:
    """Build the list of capability instances for a profile.

    Iterates over ``profile.capabilities`` — a dict mapping instance
    names to config dicts with a ``type`` key selecting the class from
    ``CAPABILITY_TYPES``.
    """
    from foreman.capabilities.mount import MountCapability

    cap_types = _get_capability_types()

    caps: list[Capability] = []
    for cap_name, cap_cfg in profile.capabilities.items():
        cfg = dict(cap_cfg)  # copy — don't mutate the profile
        type_name = cfg.pop("type")
        cls = cap_types.get(type_name)
        if cls is None:
            raise ValueError(
                f"Unknown capability type {type_name!r} for "
                f"{cap_name!r}. Available: {sorted(cap_types)}"
            )
        caps.append(cls(name=cap_name, **cfg))

    for mount in profile.mounts:
        caps.append(MountCapability(mount))
    return caps


def all_capability_types(config: Config) -> list[type[Capability]]:
    """Return all capability classes needed across all profiles.

    Also validates that no route prefixes overlap.
    """
    cap_types: list[type[Capability]] = list(
        {
            type(cap)
            for profile in config.profiles.values()
            for cap in build_capabilities(profile, config)
        }
    )
    _validate_routes(cap_types)
    return cap_types
