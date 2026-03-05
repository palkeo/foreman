"""Tests for the capability abstraction."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from foreman.capabilities import (
    APIRoute,
    Capability,
    SetupContext,
    _validate_routes,
    all_capability_types,
    build_capabilities,
)
from foreman.capabilities.anthropic import AnthropicCapability
from foreman.capabilities.auth_proxy import AuthProxyCapability
from foreman.capabilities.mount import MountCapability, _device_name
from foreman.capabilities.openai import OpenAICapability
from foreman.config import Config, IncusConfig, MountConfig, ProfileConfig, ServerConfig
from foreman.session import Session

_ANTHROPIC_CAP = {"type": "anthropic", "api_key": "fake-key"}
_OPENAI_CAP = {
    "type": "openai",
    "api_key": "sk-test-key",
    "base_url": "http://litellm:4000/v1",
    "model": "gpt-4",
}


def _make_config() -> Config:
    return Config(
        profiles={
            "sandbox": ProfileConfig(
                template="test-template",
                capabilities={"anthropic": _ANTHROPIC_CAP},
            ),
        },
        integrations=[],
        incus=IncusConfig(timeout=10),
        server=ServerConfig(port=9999),
    )


def _make_session(profile=None) -> Session:
    return Session(
        name="test-1",
        key=("s", "t"),
        reply_handle={"type": "stream"},
        integration=MagicMock(),
        profile=profile or ProfileConfig(template="test-template"),
        audit_log=MagicMock(),
    )


def _make_ctx(session=None, config=None) -> SetupContext:
    session = session or _make_session()
    session.api_base = "http://10.0.0.1:9999"
    config = config or _make_config()
    return SetupContext(
        bridge_ip="10.0.0.1",
        session=session,
        config=config,
    )


# ---------------------------------------------------------------------------
# Tests: APIRoute
# ---------------------------------------------------------------------------


class TestAPIRoute:
    def test_prefix_match(self):
        route = APIRoute(methods=frozenset({"GET"}), prefix="/api/")
        assert route.matches("/api/v4/projects")
        assert not route.matches("/anthropic/v1/messages")

    def test_pattern_match(self):
        import re

        pat = re.compile(r"^/.+\.git/(info/refs|git-upload-pack)$")
        route = APIRoute(methods=frozenset({"GET"}), pattern=pat)
        assert route.matches("/repo.git/info/refs")
        assert not route.matches("/api/v4/projects")

    def test_no_prefix_or_pattern(self):
        route = APIRoute(methods=frozenset({"GET"}))
        assert not route.matches("/anything")


# ---------------------------------------------------------------------------
# Tests: Capability base class
# ---------------------------------------------------------------------------


class TestCapabilityBase:
    def test_default_methods_are_noops(self):
        cap = Capability()
        ctx = _make_ctx()
        assert cap.env_vars(ctx) == {}
        cap.pre_start_container(ctx)  # should not raise
        assert cap.prompt_notes() == ""
        assert cap.rewrite_outgoing("hello", proxy_base="http://x") == "hello"
        assert cap.api_routes() == []


# ---------------------------------------------------------------------------
# Tests: AnthropicCapability
# ---------------------------------------------------------------------------


class TestAnthropicCapability:
    def _make_cap(self):
        return AnthropicCapability(name="anthropic", api_key="fake-key")

    def test_env_vars(self):
        cap = self._make_cap()
        ctx = _make_ctx()
        env = cap.env_vars(ctx)
        assert env["ANTHROPIC_API_KEY"] == ctx.session.secret
        assert env["ANTHROPIC_BASE_URL"] == "https://api.anthropic.com"

    def test_matches(self):
        cap = self._make_cap()
        assert cap.matches("api.anthropic.com", "POST", "/v1/messages")
        assert not cap.matches("other.com", "POST", "/v1/messages")
        assert not cap.matches("api.anthropic.com", "GET", "/v1/messages")
        assert not cap.matches("api.anthropic.com", "POST", "/other")

    def test_no_prompt_notes(self):
        cap = self._make_cap()
        assert cap.prompt_notes() == ""

    def test_no_rewrite(self):
        cap = self._make_cap()
        assert cap.rewrite_outgoing("text", proxy_base="http://x") == "text"


# ---------------------------------------------------------------------------
# Tests: OpenAICapability
# ---------------------------------------------------------------------------


class TestOpenAICapability:
    def _make_cap(self):
        return OpenAICapability(
            name="openai",
            api_key="sk-test-key",
            base_url="http://litellm:4000/v1",
            model="gpt-4",
        )

    def test_env_vars(self):
        cap = self._make_cap()
        ctx = _make_ctx()
        env = cap.env_vars(ctx)
        assert env["OPENAI_API_KEY"] == ctx.session.secret
        assert env["OPENAI_BASE_URL"] == "http://litellm:4000/v1"
        assert env["OPENAI_MODEL"] == "gpt-4"

    def test_matches(self):
        cap = self._make_cap()
        assert cap.matches("litellm", "POST", "/v1/chat/completions")
        assert cap.matches("litellm", "GET", "/v1/models")
        assert cap.matches("litellm", "POST", "/api/chat")
        # Non-API paths must be rejected (admin endpoints, etc.)
        assert not cap.matches("litellm", "GET", "/admin/config")
        assert not cap.matches("litellm", "GET", "/health")
        assert not cap.matches("other.com", "GET", "/")

    def test_no_prompt_notes(self):
        cap = self._make_cap()
        assert cap.prompt_notes() == ""

    def test_no_rewrite(self):
        cap = self._make_cap()
        assert cap.rewrite_outgoing("hello", proxy_base="http://x") == "hello"


# ---------------------------------------------------------------------------
# Tests: MountCapability
# ---------------------------------------------------------------------------


class TestMountCapability:
    def test_pre_start_container(self):
        mount = MountConfig(
            source="/data/logs",
            dest="/home/user/logs",
            prompt="Logs here.",
            read_only=True,
        )
        cap = MountCapability(mount)
        ctx = _make_ctx()

        with patch("foreman.capabilities.mount.incus") as mock_incus:
            cap.pre_start_container(ctx)

        mock_incus.add_disk_device.assert_called_once()
        call_args = mock_incus.add_disk_device.call_args
        assert call_args.args[1] == _device_name("/home/user/logs")
        assert call_args.args[2] == "/data/logs"
        assert call_args.args[3] == "/home/user/logs"
        assert call_args.kwargs.get("readonly") is True

    def test_prompt_notes(self):
        mount = MountConfig(
            source="/data/logs",
            dest="/home/user/logs",
            prompt="Session logs are at ~/logs.",
            read_only=True,
        )
        cap = MountCapability(mount)
        assert cap.prompt_notes() == "Session logs are at ~/logs."

    def test_no_env_vars(self):
        mount = MountConfig(
            source="/a",
            dest="/b",
            prompt="X.",
            read_only=False,
        )
        cap = MountCapability(mount)
        ctx = _make_ctx()
        assert cap.env_vars(ctx) == {}

    def test_no_api_routes(self):
        assert MountCapability.api_routes() == []


# ---------------------------------------------------------------------------
# Tests: build_capabilities
# ---------------------------------------------------------------------------


class TestBuildCapabilities:
    def test_no_capabilities(self):
        profile = ProfileConfig(template="t")
        config = _make_config()
        caps = build_capabilities(profile, config)
        assert len(caps) == 0

    def test_anthropic_only(self):
        profile = ProfileConfig(
            template="t",
            capabilities={"anthropic": _ANTHROPIC_CAP},
        )
        config = _make_config()
        caps = build_capabilities(profile, config)
        cap_names = [type(c).__name__ for c in caps]
        assert "AnthropicCapability" in cap_names

    def test_mount_profile_gets_mount_cap(self):
        mounts = (
            MountConfig(
                source="/data",
                dest="/mnt/data",
                prompt="Data.",
                read_only=True,
            ),
        )
        profile = ProfileConfig(
            template="t",
            capabilities={"anthropic": _ANTHROPIC_CAP},
            mounts=mounts,
        )
        config = _make_config()
        caps = build_capabilities(profile, config)
        cap_names = [type(c).__name__ for c in caps]
        assert "AnthropicCapability" in cap_names
        assert "MountCapability" in cap_names

    def test_multiple_mounts_produce_multiple_caps(self):
        mounts = (
            MountConfig(
                source="/a",
                dest="/mnt/a",
                prompt="A.",
                read_only=True,
            ),
            MountConfig(
                source="/b",
                dest="/mnt/b",
                prompt="B.",
                read_only=False,
            ),
        )
        profile = ProfileConfig(
            template="t",
            capabilities={"anthropic": _ANTHROPIC_CAP},
            mounts=mounts,
        )
        config = _make_config()
        caps = build_capabilities(profile, config)
        mount_caps = [c for c in caps if isinstance(c, MountCapability)]
        assert len(mount_caps) == 2

    def test_openai_only(self):
        profile = ProfileConfig(
            template="t",
            capabilities={"openai": _OPENAI_CAP},
        )
        config = _make_config()
        caps = build_capabilities(profile, config)
        cap_names = [type(c).__name__ for c in caps]
        assert "OpenAICapability" in cap_names

    def test_openai_with_anthropic(self):
        profile = ProfileConfig(
            template="t",
            capabilities={
                "openai": _OPENAI_CAP,
                "anthropic": _ANTHROPIC_CAP,
            },
        )
        config = _make_config()
        caps = build_capabilities(profile, config)
        cap_names = [type(c).__name__ for c in caps]
        assert "OpenAICapability" in cap_names
        assert "AnthropicCapability" in cap_names

    def test_all_capabilities(self):
        mounts = (
            MountConfig(
                source="/data",
                dest="/mnt/data",
                prompt="Data.",
                read_only=False,
            ),
        )
        profile = ProfileConfig(
            template="t",
            capabilities={
                "anthropic": _ANTHROPIC_CAP,
                "openai": _OPENAI_CAP,
            },
            mounts=mounts,
        )
        config = _make_config()
        caps = build_capabilities(profile, config)
        cap_names = [type(c).__name__ for c in caps]
        assert "AnthropicCapability" in cap_names
        assert "OpenAICapability" in cap_names
        assert "MountCapability" in cap_names


# ---------------------------------------------------------------------------
# Tests: all_capability_types
# ---------------------------------------------------------------------------


class TestAllCapabilityTypes:
    def test_anthropic_only(self):
        config = _make_config()
        types = all_capability_types(config)
        assert AnthropicCapability in types

    def test_no_capabilities(self):
        config = Config(
            profiles={"sandbox": ProfileConfig(template="t")},
            integrations=[],
        )
        types = all_capability_types(config)
        assert AnthropicCapability not in types

    def test_openai_only(self):
        config = Config(
            profiles={
                "local": ProfileConfig(
                    template="t",
                    capabilities={"openai": _OPENAI_CAP},
                ),
            },
            integrations=[],
        )
        types = all_capability_types(config)
        assert OpenAICapability in types
        assert AnthropicCapability not in types

    def test_openai_and_anthropic_separate_profiles(self):
        config = Config(
            profiles={
                "claude": ProfileConfig(
                    template="t",
                    capabilities={"anthropic": _ANTHROPIC_CAP},
                ),
                "local": ProfileConfig(
                    template="t",
                    capabilities={"openai": _OPENAI_CAP},
                ),
            },
            integrations=[],
        )
        types = all_capability_types(config)
        assert AnthropicCapability in types
        assert OpenAICapability in types


# ---------------------------------------------------------------------------
# Tests: route validation
# ---------------------------------------------------------------------------


class TestRouteValidation:
    def test_no_overlap(self):
        # Migrated capabilities have no API routes — should not raise
        _validate_routes([AnthropicCapability, OpenAICapability])

    def test_detects_overlap(self):
        class CapA(Capability):
            name = "a"

            @classmethod
            def api_routes(cls):
                return [APIRoute(methods=frozenset({"GET"}), prefix="/test/")]

        class CapB(Capability):
            name = "b"

            @classmethod
            def api_routes(cls):
                return [APIRoute(methods=frozenset({"GET"}), prefix="/test/")]

        with pytest.raises(ValueError, match=r"Overlapping route prefixes"):
            _validate_routes([CapA, CapB])
