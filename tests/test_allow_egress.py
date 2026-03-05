"""Tests for the allow_egress capability (direct network access via ACL)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from foreman.capabilities import (
    Capability,
    SetupContext,
    build_capabilities,
)
from foreman.capabilities.allow_egress import AllowEgressCapability
from foreman.config import Config, ProfileConfig
from foreman.session import Session

_EGRESS_CAP = {
    "type": "allow_egress",
    "allows": [("10.0.0.50", 8545), ("10.0.0.50", 8546)],
    "prompt": "You have access to an Ethereum JSON-RPC node.",
}

_EGRESS_CAP_SINGLE = {
    "type": "allow_egress",
    "allows": [("10.0.0.50", 8545)],
    "prompt": "HTTP only.",
}


def _make_session(profile=None) -> Session:
    return Session(
        name="test-egress-1",
        key=("s", "t"),
        reply_handle={"type": "stream"},
        integration=MagicMock(),
        profile=profile or ProfileConfig(template="test-template"),
        audit_log=MagicMock(),
    )


def _make_ctx(session=None) -> SetupContext:
    session = session or _make_session()
    session.api_base = "http://10.0.0.1:9999"
    return SetupContext(
        bridge_ip="10.0.0.1",
        session=session,
        config=Config(
            profiles={"sandbox": ProfileConfig(template="t")},
            integrations=[],
        ),
    )


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------


class TestAllowEgressConfig:
    def test_valid_dual_endpoint(self):
        cap = AllowEgressCapability(name="eth", **_EGRESS_CAP)
        assert len(cap._allows) == 2

    def test_valid_single_endpoint(self):
        cap = AllowEgressCapability(name="eth", **_EGRESS_CAP_SINGLE)
        assert len(cap._allows) == 1

    def test_empty_allows_raises(self):
        with pytest.raises(ValueError, match="non-empty list"):
            AllowEgressCapability(name="eth", allows=[], prompt="")

    def test_missing_allows_raises(self):
        with pytest.raises(ValueError, match="non-empty list"):
            AllowEgressCapability(name="eth", prompt="")

    def test_empty_host_raises(self):
        with pytest.raises(ValueError, match="empty host"):
            AllowEgressCapability(name="eth", allows=[("", 8545)], prompt="")

    def test_port_coerced_to_int(self):
        cap = AllowEgressCapability(
            name="eth", allows=[("10.0.0.1", "8545")], prompt=""
        )
        assert cap._allows == [("10.0.0.1", 8545)]


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------


class TestAllowEgressPrompt:
    def test_prompt_notes(self):
        cap = AllowEgressCapability(name="eth", **_EGRESS_CAP)
        assert "Ethereum" in cap.prompt_notes()

    def test_empty_prompt(self):
        cap = AllowEgressCapability(name="eth", allows=[("10.0.0.1", 80)], prompt="")
        assert cap.prompt_notes() == ""


# ---------------------------------------------------------------------------
# No env vars (simplified capability)
# ---------------------------------------------------------------------------


class TestAllowEgressEnvVars:
    def test_no_env_vars(self):
        cap = AllowEgressCapability(name="eth", **_EGRESS_CAP)
        ctx = _make_ctx()
        assert cap.env_vars(ctx) == {}


# ---------------------------------------------------------------------------
# Network allows
# ---------------------------------------------------------------------------


class TestAllowEgressNetworkAllows:
    def test_returns_host_port_pairs(self):
        cap = AllowEgressCapability(name="eth", **_EGRESS_CAP)
        allows = cap.network_allows()
        assert ("10.0.0.50", 8545) in allows
        assert ("10.0.0.50", 8546) in allows

    def test_single_endpoint(self):
        cap = AllowEgressCapability(name="eth", **_EGRESS_CAP_SINGLE)
        allows = cap.network_allows()
        assert allows == [("10.0.0.50", 8545)]

    def test_returns_copy(self):
        """network_allows() returns a copy, not the internal list."""
        cap = AllowEgressCapability(name="eth", **_EGRESS_CAP_SINGLE)
        a = cap.network_allows()
        b = cap.network_allows()
        assert a == b
        assert a is not b


# ---------------------------------------------------------------------------
# Base class default
# ---------------------------------------------------------------------------


class TestCapabilityNetworkAllows:
    def test_default_returns_empty(self):
        cap = Capability()
        assert cap.network_allows() == []


# ---------------------------------------------------------------------------
# Proxy interface (should not match anything)
# ---------------------------------------------------------------------------


class TestAllowEgressNoProxyMatching:
    def test_matches_returns_false(self):
        cap = AllowEgressCapability(name="eth", **_EGRESS_CAP)
        assert not cap.matches("10.0.0.50", "POST", "/")
        assert not cap.matches("other.com", "GET", "/")


# ---------------------------------------------------------------------------
# build_capabilities integration
# ---------------------------------------------------------------------------


class TestAllowEgressBuildCapabilities:
    def test_registered(self):
        profile = ProfileConfig(
            template="t",
            capabilities={"ethereum": _EGRESS_CAP},
        )
        config = Config(
            profiles={"sandbox": profile},
            integrations=[],
        )
        caps = build_capabilities(profile, config)
        egress_caps = [c for c in caps if isinstance(c, AllowEgressCapability)]
        assert len(egress_caps) == 1
        assert egress_caps[0].network_allows() == [
            ("10.0.0.50", 8545),
            ("10.0.0.50", 8546),
        ]
