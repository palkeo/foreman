"""Allow-egress capability: direct network access to internal services.

Grants the container direct TCP access to specific host:port endpoints
by adding ACL egress rules to the Incus network.  Traffic flows
directly between the container and the upstream service — no proxy
hop, no MITM, no audit logging of individual requests.

Use this for internal services where:
- The proxy overhead or complexity isn't justified
- WebSocket or other non-HTTP protocols are needed natively
- The service has no authentication (so proxy credential injection
  adds no value)

Example configuration::

    "ethereum": {
        "type": "allow_egress",
        "allows": [("10.0.0.50", 8545), ("10.0.0.50", 8546)],
        "prompt": "You have access to an Ethereum JSON-RPC node at ...",
    }
"""

from __future__ import annotations

from typing import Any

from foreman.capabilities import Capability


class AllowEgressCapability(Capability):
    """Direct network access to internal services via ACL whitelisting."""

    def __init__(self, name: str, **kwargs: Any) -> None:
        self.name = name
        self._prompt: str = kwargs.get("prompt", "")

        raw_allows = kwargs.get("allows", [])
        if not raw_allows:
            raise ValueError(
                f"AllowEgressCapability {name!r}: 'allows' is required "
                f"and must be a non-empty list of (host, port) pairs"
            )

        self._allows: list[tuple[str, int]] = []
        for item in raw_allows:
            host, port = item
            if not host:
                raise ValueError(
                    f"AllowEgressCapability {name!r}: "
                    f"empty host in allows entry {item!r}"
                )
            self._allows.append((str(host), int(port)))

    def prompt_notes(self) -> str:
        return self._prompt

    def network_allows(self) -> list[tuple[str, int]]:
        """Return (host, port) pairs that need ACL egress rules."""
        return list(self._allows)
