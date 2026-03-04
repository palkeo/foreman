"""Tests for the session manager and run_session."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass
from unittest.mock import MagicMock, patch

from fake_integration import FakeIntegration

from foreman.audit import SessionLog
from foreman.capabilities import build_capabilities
from foreman.channel import ChannelServer, SessionChannel
from foreman.config import (
    Config,
    IncusConfig,
    MountConfig,
    ProfileConfig,
    ServerConfig,
)
from foreman.session import (
    Session,
    SessionManager,
    Verbosity,
    _check_timeout_thresholds,
    _handle_runtime_extension,
    profile_prompt_notes,
    run_session,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_ANTHROPIC_CAP = {"type": "anthropic", "api_key": "fake-key"}
_EGRESS_CAP = {
    "type": "allow_egress",
    "allows": [("10.0.0.50", 8545), ("10.0.0.50", 8546)],
    "prompt": "You have access to an Ethereum JSON-RPC node.",
}

PROFILES = {
    "sandbox": ProfileConfig(
        template="test-template",
        max_runtime=30,
        capabilities={"anthropic": _ANTHROPIC_CAP},
    )
}


@dataclass(frozen=True)
class Message:
    author: str
    content: str
    timestamp: str
    id: int = 0

    def to_json(self) -> dict:
        return {
            "author": self.author,
            "content": self.content,
            "timestamp": self.timestamp,
        }

    def to_agent(self) -> str:
        return f"[{self.author}] {self.content}"


def _make_session(
    *,
    key: tuple[str, ...] = ("s", "t"),
    integration=None,
    profile=None,
    name: str = "test-1",
    audit_log=None,
) -> Session:
    return Session(
        name=name,
        key=key,
        reply_handle={
            "type": "stream",
            "display_recipient": "s",
            "subject": "t",
        },
        integration=integration or FakeIntegration(),
        profile=profile or ProfileConfig(template="foreman-template-anthropic"),
        audit_log=audit_log or MagicMock(),
    )


def _make_messages() -> list[Message]:
    return [
        Message(
            author="Alice",
            content="hello",
            timestamp="2025-01-01 12:00",
            id=1,
        ),
    ]


def _make_config() -> Config:
    return Config(
        profiles=PROFILES,
        integrations=[],
        incus=IncusConfig(timeout=10),
        server=ServerConfig(port=9999),
    )


class MockIntegration:
    """A mock integration that records calls."""

    INTEGRATION_NAME = "test"

    def __init__(self) -> None:
        self.self_identifier = "bot@test.com"
        self.replies: list[tuple[Session, str]] = []

    def send_reply(self, session: Session, content: str) -> None:
        self.replies.append((session, content))

    def fetch_context(self, session: Session) -> tuple[list[Message], str]:
        return _make_messages(), "token-1"

    def agent_prompt_vars(self, session: Session) -> dict[str, str]:
        return {"integration_prompt": ""}

    def session_start_metadata(self, session: Session) -> dict[str, object]:
        return {}

    def on_session_start(self, session: Session) -> None:
        pass

    def on_session_end(self, session: Session) -> None:
        pass

    def on_agent_active(self, session: Session) -> None:
        pass

    def on_agent_idle(self, session: Session) -> None:
        pass


def _mock_incus_attrs():
    """Return attr-name -> mock dict for patch.multiple on incus."""
    return {
        "get_template_bridge": MagicMock(return_value="incusbr0"),
        "get_bridge_ip": MagicMock(return_value="10.0.0.1"),
        "ensure_profile_acl": MagicMock(return_value="foreman-test-incusbr0"),
        "add_acl_egress_rule": MagicMock(),
        "restrict_network": MagicMock(),
        "generate_instance_name": MagicMock(return_value="foreman-test-1"),
        "create_instance": MagicMock(),
        "start_instance": MagicMock(),
        "wait_for_agent": MagicMock(),
        "wait_for_network": MagicMock(),
        "harden_nic": MagicMock(),
        "block_dns": MagicMock(),
        "push_file": MagicMock(),
        "push_bytes": MagicMock(),
        "exec_command": MagicMock(),
        "delete_instance": MagicMock(),
        "add_disk_device": MagicMock(),
        "add_unix_char_device": MagicMock(),
        "is_vm": MagicMock(return_value=False),
    }


def _make_fake_channel(
    secret: str, message_sequence: list[dict]
) -> tuple[MagicMock, Callable, Callable]:
    """Create a mock SessionChannel and side-effects for the channel server.

    *message_sequence* is the list of messages dispatched via the
    on_message callback (simulating the channel reader thread).
    The first message should be ``{"type": "ready"}`` for the handshake.

    Returns (channel, register_side_effect, wait_side_effect) — install
    these on the ChannelServer mock for ``register_callbacks``
    and ``wait_for_connection`` respectively.
    """
    channel = MagicMock(spec=SessionChannel)
    channel.secret = secret
    done_event = threading.Event()
    channel.done = done_event

    # Captured by register, used by wait.
    callbacks: dict[str, tuple] = {}

    def _register_side_effect(secret, on_message, on_close=None):
        callbacks[secret] = (on_message, on_close)

    def _wait_side_effect(secret, timeout):
        on_message, on_close = callbacks[secret]

        # Deliver the message sequence through the callback in a thread
        # (simulating the channel reader thread).
        def _drain():
            for msg in message_sequence:
                on_message(msg)
            done_event.set()
            if on_close:
                on_close()

        threading.Thread(target=_drain, daemon=True).start()
        return channel

    return channel, _register_side_effect, _wait_side_effect


# Standard ready sequence for tests that don't care about messages.
_READY_DONE = [{"type": "ready"}]


@dataclass
class RunSessionFixture:
    """All the pieces needed to call run_session in tests."""

    integration: MockIntegration
    config: Config
    session: Session
    session_mgr: SessionManager
    channel_server: ChannelServer
    mock_channel: MagicMock
    register_side_effect: Callable
    wait_side_effect: Callable
    incus_mocks: dict[str, MagicMock]

    def run(self) -> None:
        """Execute run_session with patched incus and channel server."""
        with (
            patch.multiple("foreman.session.incus", **self.incus_mocks),
            patch.object(
                self.channel_server,
                "register_callbacks",
                side_effect=self.register_side_effect,
            ),
            patch.object(
                self.channel_server,
                "wait_for_connection",
                side_effect=self.wait_side_effect,
            ),
        ):
            run_session(self.session, self.config, self.session_mgr)

    def cleanup(self) -> None:
        self.channel_server.shutdown()


def _setup_run_session(
    *,
    profile: ProfileConfig | None = None,
    recv_sequence: list[dict] | None = None,
    session_name: str = "test-1",
    audit_log=None,
) -> RunSessionFixture:
    """Build all the pieces for a run_session test."""
    integration = MockIntegration()
    config = _make_config()
    session = _make_session(
        integration=integration,
        profile=profile or PROFILES["sandbox"],
        name=session_name,
        audit_log=audit_log,
    )
    session_mgr = SessionManager()
    cs = ChannelServer(session_mgr, port=0)
    cs.start()
    session_mgr.channel_server = cs
    incus_mocks = _mock_incus_attrs()
    mock_channel, register_side_effect, wait_side_effect = _make_fake_channel(
        session.secret, recv_sequence or _READY_DONE
    )

    return RunSessionFixture(
        integration=integration,
        config=config,
        session=session,
        session_mgr=session_mgr,
        channel_server=cs,
        mock_channel=mock_channel,
        register_side_effect=register_side_effect,
        wait_side_effect=wait_side_effect,
        incus_mocks=incus_mocks,
    )


# ---------------------------------------------------------------------------
# Tests: SessionManager
# ---------------------------------------------------------------------------


class TestSessionManager:
    def test_register_assigns_unique_secrets(self):
        mgr = SessionManager()
        s1 = _make_session()
        s2 = _make_session()
        mgr.register(s1)
        mgr.register(s2)
        assert s1.secret != s2.secret

    def test_get_session_valid(self):
        mgr = SessionManager()
        s = _make_session()
        mgr.register(s)
        assert mgr.get_session(s.secret) is s

    def test_get_session_invalid(self):
        mgr = SessionManager()
        assert mgr.get_session("nonexistent") is None

    def test_destroy_session(self):
        mgr = SessionManager()
        s = _make_session()
        mgr.register(s)
        mgr.destroy_session(s.secret)
        assert mgr.get_session(s.secret) is None

    def test_destroy_nonexistent_no_error(self):
        mgr = SessionManager()
        mgr.destroy_session("doesnt-exist")

    def test_session_has_created_at(self):
        mgr = SessionManager()
        s = _make_session()
        mgr.register(s)
        assert s.created_at is not None


# ---------------------------------------------------------------------------
# Tests: Session cost tracking
# ---------------------------------------------------------------------------


class TestSessionCostTracking:
    def test_initial_cost_is_zero(self):
        s = _make_session()
        assert s.total_cost_usd == 0.0

    def test_cost_accumulates(self):
        s = _make_session()
        s.total_cost_usd += 1.5
        s.total_cost_usd += 0.3
        assert abs(s.total_cost_usd - 1.8) < 1e-9


# ---------------------------------------------------------------------------
# Tests: run_session
# ---------------------------------------------------------------------------


class TestRunSession:
    def test_session_created_and_destroyed(self):
        f = _setup_run_session()
        f.run()
        f.cleanup()
        assert f.session_mgr.get_session("anything") is None

    def test_pushes_secret_to_container(self):
        f = _setup_run_session()
        f.run()
        f.cleanup()

        push_bytes = f.incus_mocks["push_bytes"]
        assert push_bytes.called
        secret_pushes = [
            call
            for call in push_bytes.call_args_list
            if call.args[2] == "/etc/foreman-secret"
        ]
        assert len(secret_pushes) >= 1
        secret_data = json.loads(secret_pushes[0].args[1])
        assert secret_data["secret"] == f.session.secret
        assert secret_data["host"] == "10.0.0.1"
        assert "port" in secret_data

    def test_sends_config_to_channel(self):
        f = _setup_run_session()
        f.run()
        f.cleanup()

        f.mock_channel.send_config.assert_called_once()
        call_kwargs = f.mock_channel.send_config.call_args.kwargs
        assert "prompt" not in call_kwargs
        assert "Foreman" in call_kwargs["system_prompt"]  # agent_prompt template
        assert "env" in call_kwargs

    def test_pushes_context_file_when_history(self):
        f = _setup_run_session()
        f.run()
        f.cleanup()

        push_bytes = f.incus_mocks["push_bytes"]
        context_pushes = [
            call for call in push_bytes.call_args_list if "context.json" in call.args[2]
        ]
        # fetch_context returns messages, so context file should be pushed
        assert len(context_pushes) == 1
        context_data = json.loads(context_pushes[0].args[1])
        assert len(context_data) == 1
        assert context_data[0]["author"] == "Alice"

    def test_restrict_network_called_when_no_internet(self):
        profile = ProfileConfig(template="test-template", internet=False)
        f = _setup_run_session(profile=profile)
        f.run()
        f.cleanup()
        f.incus_mocks["restrict_network"].assert_called_once()

    def test_harden_nic_called_always(self):
        """NIC security filters are applied unconditionally."""
        for internet in (True, False):
            profile = ProfileConfig(template="test-template", internet=internet)
            f = _setup_run_session(profile=profile)
            f.run()
            f.cleanup()
            f.incus_mocks["harden_nic"].assert_called_once()

    def test_no_restrict_when_internet_enabled(self):
        profile = ProfileConfig(template="test-template", internet=True)
        f = _setup_run_session(profile=profile)
        f.run()
        f.cleanup()
        f.incus_mocks["restrict_network"].assert_not_called()

    def test_error_handling_posts_error_reply(self):
        f = _setup_run_session()
        # Override incus mock to raise on first call
        with patch(
            "foreman.session.incus.get_template_bridge",
            side_effect=RuntimeError("boom"),
        ):
            run_session(f.session, f.config, f.session_mgr)
        f.cleanup()
        assert len(f.integration.replies) == 1
        assert "sorry" in f.integration.replies[0][1].lower()

    def test_session_deadline_set(self):
        f = _setup_run_session()
        f.run()
        f.cleanup()
        assert f.session.original_timeout == 30
        assert f.session.deadline > 0

    def test_disk_device_added_when_mounts(self, tmp_path):
        mounts = (
            MountConfig(
                source="/data/logs",
                dest="/home/user/logs",
                read_only=True,
                prompt="Logs at ~/logs.",
            ),
        )
        profile = ProfileConfig(
            template="test-template",
            max_runtime=30,
            mounts=mounts,
        )
        f = _setup_run_session(
            profile=profile,
            session_name="test-mount",
            audit_log=SessionLog("test-mount", log_root=tmp_path),
        )
        f.run()
        f.cleanup()
        f.incus_mocks["add_disk_device"].assert_called_once()

    def test_disk_device_not_added_when_no_mounts(self):
        profile = ProfileConfig(
            template="test-template",
            max_runtime=30,
        )
        f = _setup_run_session(profile=profile)
        f.run()
        f.cleanup()
        f.incus_mocks["add_disk_device"].assert_not_called()

    def test_multiple_disk_devices_added(self, tmp_path):
        mounts = (
            MountConfig(source="/data/a", dest="/mnt/a", prompt="A.", read_only=True),
            MountConfig(source="/data/b", dest="/mnt/b", prompt="B.", read_only=False),
        )
        profile = ProfileConfig(
            template="test-template",
            max_runtime=30,
            mounts=mounts,
        )
        f = _setup_run_session(
            profile=profile,
            session_name="test-multi-mount",
            audit_log=SessionLog("test-multi-mount", log_root=tmp_path),
        )
        f.run()
        f.cleanup()
        assert f.incus_mocks["add_disk_device"].call_count == 2

    def test_kvm_device_added_when_enabled(self):
        profile = ProfileConfig(
            template="test-template",
            max_runtime=30,
            kvm=True,
        )
        f = _setup_run_session(profile=profile)
        f.run()
        f.cleanup()
        mock = f.incus_mocks["add_unix_char_device"]
        mock.assert_called_once()
        args = mock.call_args.args
        assert args[1] == "kvm"
        assert args[2] == "/dev/kvm"

    def test_kvm_device_not_added_when_disabled(self):
        profile = ProfileConfig(
            template="test-template",
            max_runtime=30,
            kvm=False,
        )
        f = _setup_run_session(profile=profile)
        f.run()
        f.cleanup()
        f.incus_mocks["add_unix_char_device"].assert_not_called()

    def test_audit_log_events_emitted(self, tmp_path):
        audit_log = SessionLog("test-audit", log_root=tmp_path)
        f = _setup_run_session(audit_log=audit_log)
        f.run()
        f.cleanup()

        lines = audit_log.path.read_text().strip().split("\n")
        events = [json.loads(line)["event"] for line in lines]
        assert "session_start" in events
        assert "prompt" in events
        assert "session_end" in events

    def test_no_proxy_includes_egress_hosts(self):
        """allow_egress IPs are added to NO_PROXY so HTTP clients bypass the proxy."""
        profile = ProfileConfig(
            template="test-template",
            internet=False,
            max_runtime=30,
            capabilities={"ethereum": _EGRESS_CAP},
        )
        f = _setup_run_session(profile=profile)
        f.run()
        f.cleanup()

        env = f.mock_channel.send_config.call_args.kwargs["env"]
        no_proxy_entries = env["NO_PROXY"].split(",")
        assert "10.0.0.50" in no_proxy_entries
        # Same host with two ports should only appear once (dedup).
        assert no_proxy_entries.count("10.0.0.50") == 1
        # Default entries are still present.
        assert "10.0.0.1" in no_proxy_entries  # bridge IP
        # Both upper and lower case variants should match.
        assert env["NO_PROXY"] == env["no_proxy"]


# ---------------------------------------------------------------------------
# Tests: message loop helpers
# ---------------------------------------------------------------------------


class TestCheckTimeoutThresholds:
    def test_sends_warning_at_threshold(self):
        session = _make_session()
        session.original_timeout = 100
        session.channel = MagicMock(spec=SessionChannel)
        session._ready.set()

        # remaining = 9s, threshold at 1/10 = 10s -> should fire
        _check_timeout_thresholds(session, remaining=9.0)
        session.channel.send_timeout_warning.assert_called_once_with(9)
        assert "1/10" in session.crossed_thresholds

    def test_no_warning_above_threshold(self):
        session = _make_session()
        session.original_timeout = 100
        session.channel = MagicMock(spec=SessionChannel)
        session._ready.set()

        _check_timeout_thresholds(session, remaining=50.0)
        session.channel.send_timeout_warning.assert_not_called()


# ---------------------------------------------------------------------------
# Tests: profile_prompt_notes
# ---------------------------------------------------------------------------


class TestProfilePromptNotes:
    def test_no_internet_produces_note(self):
        profile = ProfileConfig(template="t", internet=False)
        result = profile_prompt_notes(profile)
        assert "do not have internet" in result

    def test_internet_enabled_no_note(self):
        profile = ProfileConfig(template="t", internet=True)
        result = profile_prompt_notes(profile)
        assert "internet" not in result

    def test_mounts_with_prompt_produces_note(self):
        mounts = (
            MountConfig(
                source="/data/logs",
                dest="/home/user/foreman-logs",
                read_only=True,
                prompt="Session logs are at ~/foreman-logs.",
            ),
        )
        profile = ProfileConfig(template="t", mounts=mounts)
        caps = build_capabilities(profile, _make_config())
        result = profile_prompt_notes(profile, caps)
        assert "foreman-logs" in result

    def test_no_mounts_no_note(self):
        profile = ProfileConfig(template="t")
        caps = build_capabilities(profile, _make_config())
        result = profile_prompt_notes(profile, caps)
        assert "foreman-logs" not in result

    def test_kvm_enabled_produces_note(self):
        profile = ProfileConfig(template="t", kvm=True)
        result = profile_prompt_notes(profile)
        assert "/dev/kvm" in result

    def test_kvm_disabled_no_note(self):
        profile = ProfileConfig(template="t", kvm=False)
        result = profile_prompt_notes(profile)
        assert "/dev/kvm" not in result

    def test_both_flags_produce_both_notes(self):
        profile = ProfileConfig(
            template="t",
            internet=False,
            capabilities={"anthropic": _ANTHROPIC_CAP},
        )
        caps = build_capabilities(profile, _make_config())
        result = profile_prompt_notes(profile, caps)
        assert "do not have internet" in result


# ---------------------------------------------------------------------------
# Tests: runtime extension
# ---------------------------------------------------------------------------


class TestHandleRuntimeExtension:
    def test_grants_extension_and_resets_deadline(self):
        session = _make_session()
        session.original_timeout = 100
        session.deadline = 10.0  # about to expire
        session.runtime_extension_count = 0
        session.channel = MagicMock(spec=SessionChannel)
        session._ready.set()

        _handle_runtime_extension(session)

        assert session.runtime_extension_count == 1
        # Deadline should have been reset to ~now + 100
        assert session.deadline > 50.0
        session.channel.send_message.assert_called_once()
        assert "extended" in session.channel.send_message.call_args[0][0].lower()

    def test_clears_crossed_thresholds(self):
        session = _make_session()
        session.original_timeout = 100
        session.deadline = 10.0
        session.crossed_thresholds = {"1/10", "1/100"}
        session.channel = MagicMock(spec=SessionChannel)
        session._ready.set()

        _handle_runtime_extension(session)

        assert session.crossed_thresholds == set()

    def test_sends_reply_to_integration(self):
        integration = MockIntegration()
        session = _make_session(integration=integration)
        session.original_timeout = 100
        session.deadline = 10.0
        session.channel = MagicMock(spec=SessionChannel)
        session._ready.set()

        _handle_runtime_extension(session)

        assert len(integration.replies) == 1
        _, reply_text = integration.replies[0]
        assert "extended" in reply_text.lower()
        assert "1/5" in reply_text

    def test_denies_when_max_reached(self):
        integration = MockIntegration()
        session = _make_session(
            integration=integration,
            profile=ProfileConfig(template="t", max_runtime_extensions=3),
        )
        session.original_timeout = 100
        session.runtime_extension_count = 3
        old_deadline = session.deadline
        session.channel = MagicMock(spec=SessionChannel)
        session._ready.set()

        _handle_runtime_extension(session)

        assert session.runtime_extension_count == 3  # not incremented
        assert session.deadline == old_deadline  # not changed
        assert len(integration.replies) == 1
        _, reply_text = integration.replies[0]
        assert "denied" in reply_text.lower()
        session.channel.send_message.assert_not_called()

    def test_increments_count_each_call(self):
        session = _make_session()
        session.original_timeout = 100
        session.deadline = 10.0
        session.channel = MagicMock(spec=SessionChannel)
        session._ready.set()

        _handle_runtime_extension(session)
        _handle_runtime_extension(session)

        assert session.runtime_extension_count == 2

    def test_audit_log_on_grant(self):
        audit_log = MagicMock()
        session = _make_session(audit_log=audit_log)
        session.original_timeout = 100
        session.deadline = 10.0
        session.channel = MagicMock(spec=SessionChannel)
        session._ready.set()

        _handle_runtime_extension(session)

        audit_log.log.assert_called_once()
        call_args = audit_log.log.call_args
        assert call_args[0][0] == "runtime_extension"
        call_kwargs = call_args.kwargs
        assert call_kwargs["granted"] is True
        assert call_kwargs["count"] == 1
        assert isinstance(call_kwargs["new_remaining"], int)
        assert call_kwargs["new_remaining"] > 0

    def test_audit_log_on_deny(self):
        audit_log = MagicMock()
        session = _make_session(
            audit_log=audit_log,
            profile=ProfileConfig(template="t", max_runtime_extensions=2),
        )
        session.original_timeout = 100
        session.runtime_extension_count = 2
        session.channel = MagicMock(spec=SessionChannel)
        session._ready.set()

        _handle_runtime_extension(session)

        audit_log.log.assert_called_once_with(
            "runtime_extension",
            granted=False,
            reason="max_runtime_extensions_reached",
            count=2,
        )


# ---------------------------------------------------------------------------
# Tests: on_user_message command handling
# ---------------------------------------------------------------------------


class TestOnUserMessageExtension:
    """Test that /runtime-extension is intercepted in on_user_message."""

    def test_extension_message_not_forwarded_to_agent(self):
        ext_msg = Message(
            author="User",
            content="/runtime-extension",
            timestamp="2025-01-01 12:00",
            id=10,
        )
        session = _make_session()
        session.original_timeout = 100
        session.deadline = 10.0
        session.channel = MagicMock(spec=SessionChannel)
        session._ready.set()

        session.on_user_message(ext_msg)

        # The extension message should NOT be forwarded to the agent
        # via channel.send_message with the user's text.
        # Instead, the agent gets a Foreman notice about the extension.
        calls = session.channel.send_message.call_args_list
        assert len(calls) == 1
        assert "👷" in calls[0][0][0]
        assert "extended" in calls[0][0][0].lower()

    def test_extension_mixed_with_normal_messages(self):
        normal_msg = Message(
            author="Alice",
            content="hello",
            timestamp="2025-01-01 12:00",
            id=9,
        )
        ext_msg = Message(
            author="Bob",
            content="/runtime-extension",
            timestamp="2025-01-01 12:01",
            id=10,
        )
        session = _make_session()
        session.original_timeout = 100
        session.deadline = 10.0
        session.channel = MagicMock(spec=SessionChannel)
        session._ready.set()

        session.on_user_message(normal_msg)
        session.on_user_message(ext_msg)

        calls = session.channel.send_message.call_args_list
        # First call: normal message forwarded to agent
        assert "[Alice] hello" in calls[0][0][0]
        # Second call: Foreman notice about extension (not the user's text)
        assert "👷" in calls[1][0][0]


class TestOnUserMessageEndSession:
    """Test that /end-session is intercepted in on_user_message."""

    def test_user_end_session_calls_request_shutdown(self):
        end_msg = Message(
            author="User",
            content="/end-session",
            timestamp="2025-01-01 12:00",
            id=10,
        )
        integration = MockIntegration()
        session = _make_session(integration=integration)
        session.channel = MagicMock(spec=SessionChannel)
        session._ready.set()

        session.on_user_message(end_msg)

        assert session.shutdown.signal.reason == "user request"
        session.channel.send_message.assert_not_called()
        # request_shutdown sends a reply
        assert len(integration.replies) == 1
        assert "shutdown" in integration.replies[0][1].lower()


# ---------------------------------------------------------------------------
# Tests: message queuing before channel is ready
# ---------------------------------------------------------------------------


class TestMessageQueueing:
    """Messages arriving before the channel is ready should be queued."""

    def test_messages_queued_before_ready(self):
        """Messages sent before _ready are buffered."""
        msg1 = Message(author="Alice", content="hi", timestamp="2025-01-01 12:00", id=1)
        msg2 = Message(author="Bob", content="hey", timestamp="2025-01-01 12:01", id=2)
        session = _make_session()
        session.channel = MagicMock(spec=SessionChannel)

        session.on_user_message(msg1)
        session.on_user_message(msg2)

        session.channel.send_message.assert_not_called()
        assert len(session._pending_messages) == 2

    def test_drain_pending_returns_in_order(self):
        """drain_pending_messages() returns queued messages without sending."""
        msg1 = Message(
            author="Alice", content="first", timestamp="2025-01-01 12:00", id=1
        )
        msg2 = Message(
            author="Bob", content="second", timestamp="2025-01-01 12:01", id=2
        )
        session = _make_session()
        session.channel = MagicMock(spec=SessionChannel)

        session.on_user_message(msg1)
        session.on_user_message(msg2)

        pending = session.drain_pending_messages()

        session.channel.send_message.assert_not_called()
        assert len(pending) == 2
        assert pending[0].to_agent() == "[Alice] first"
        assert pending[1].to_agent() == "[Bob] second"
        assert len(session._pending_messages) == 0

    def test_triggering_message_before_buffered(self):
        """Simulates run_session ordering: trigger first, then follow-ups."""
        msg_followup = Message(
            author="Bob", content="follow-up", timestamp="2025-01-01 12:01", id=2
        )
        msg_trigger = Message(
            author="Alice", content="trigger", timestamp="2025-01-01 12:00", id=1
        )
        session = _make_session()
        session.channel = MagicMock(spec=SessionChannel)

        # Follow-up arrives during boot (_ready not set)
        session.on_user_message(msg_followup)
        # Agent becomes ready
        session._ready.set()
        pending = session.drain_pending_messages()
        # Triggering message goes directly (_ready is set)
        session.on_user_message(msg_trigger)
        # Then flush the buffered follow-ups
        for msg in pending:
            session.channel.send_message(msg.to_agent())

        calls = session.channel.send_message.call_args_list
        assert len(calls) == 2
        assert "[Alice] trigger" in calls[0][0][0]
        assert "[Bob] follow-up" in calls[1][0][0]

    def test_messages_sent_directly_after_ready(self):
        """After _ready is set, messages go straight to the channel."""
        session = _make_session()
        session.channel = MagicMock(spec=SessionChannel)
        session._ready.set()

        msg = Message(
            author="Alice", content="direct", timestamp="2025-01-01 12:00", id=1
        )
        session.on_user_message(msg)

        session.channel.send_message.assert_called_once()
        assert "[Alice] direct" in session.channel.send_message.call_args[0][0]

    def test_commands_work_while_queuing(self):
        """Slash commands are handled even before the agent is ready."""
        session = _make_session()
        session.original_timeout = 100
        session.deadline = 10.0
        session.channel = MagicMock(spec=SessionChannel)
        # _ready not set — agent not ready yet

        ext_msg = Message(
            author="User",
            content="/runtime-extension",
            timestamp="2025-01-01 12:00",
            id=10,
        )
        session.on_user_message(ext_msg)

        # Extension command is handled, not queued
        assert len(session._pending_messages) == 0


# ---------------------------------------------------------------------------
# Tests: request_shutdown
# ---------------------------------------------------------------------------


class TestRequestShutdown:
    def test_sets_reason_and_signals_done(self):
        integration = MockIntegration()
        session = _make_session(integration=integration)
        session.request_shutdown("API shutdown")

        assert session.shutdown.signal.reason == "API shutdown"
        assert session.shutdown.signal.clean is True
        assert session.shutdown.is_set()
        assert len(integration.replies) == 1
        _, reply = integration.replies[0]
        assert "shutdown" in reply.lower()
        assert "API shutdown" in reply

    def test_first_call_wins(self):
        integration = MockIntegration()
        session = _make_session(integration=integration)
        session.request_shutdown("first reason")
        session.request_shutdown("second reason")

        assert session.shutdown.signal.reason == "first reason"
        assert len(integration.replies) == 1


# ---------------------------------------------------------------------------
# Tests: on_agent_message routing
# ---------------------------------------------------------------------------


class TestOnAgentMessage:
    """Verbosity.SHOW_FINAL sends only final_messages,
    Verbosity.SHOW_INTERMEDIATE sends only intermediate_messages."""

    # -- show_intermediate: only intermediate messages are sent --

    def test_intermediate_sends_intermediate(self):
        """With show_intermediate, intermediate messages are streamed."""
        integration = MockIntegration()
        session = _make_session(integration=integration)
        session.verbosity = Verbosity.SHOW_INTERMEDIATE
        _im = {"type": "intermediate_message"}
        _fm = {"type": "final_message"}

        session.on_agent_message({**_im, "message": "step 1"})
        session.on_agent_message({**_im, "message": "step 2"})
        session.on_agent_message({**_fm, "message": "final (ignored)"})

        texts = [r[1] for r in integration.replies]
        assert texts == ["step 1", "step 2"]

    def test_intermediate_skips_final(self):
        """With show_intermediate, the final message is never sent."""
        integration = MockIntegration()
        session = _make_session(integration=integration)
        session.verbosity = Verbosity.SHOW_INTERMEDIATE
        _im = {"type": "intermediate_message"}
        _fm = {"type": "final_message"}

        session.on_agent_message({**_im, "message": "the answer"})
        session.on_agent_message({**_fm, "message": "the answer"})

        texts = [r[1] for r in integration.replies]
        assert texts == ["the answer"]

    def test_intermediate_no_response_dropped(self):
        """NO_RESPONSE in an intermediate message is silently dropped."""
        integration = MockIntegration()
        session = _make_session(integration=integration)
        session.verbosity = Verbosity.SHOW_INTERMEDIATE
        _im = {"type": "intermediate_message"}
        _fm = {"type": "final_message"}

        session.on_agent_message({**_im, "message": "NO_RESPONSE"})
        session.on_agent_message({**_fm, "message": "result"})

        texts = [r[1] for r in integration.replies]
        assert texts == []

    # -- show_final: only final messages are sent --

    def test_final_sends_result(self):
        """With show_final, only the final message is sent."""
        integration = MockIntegration()
        session = _make_session(integration=integration)
        session.verbosity = Verbosity.SHOW_FINAL
        _im = {"type": "intermediate_message"}
        _fm = {"type": "final_message"}

        session.on_agent_message({**_im, "message": "hidden thought"})
        session.on_agent_message({**_fm, "message": "final answer"})

        texts = [r[1] for r in integration.replies]
        assert texts == ["final answer"]

    def test_final_hides_intermediate(self):
        """With show_final, intermediate messages are not sent."""
        integration = MockIntegration()
        session = _make_session(integration=integration)
        session.verbosity = Verbosity.SHOW_FINAL
        _im = {"type": "intermediate_message"}
        _fm = {"type": "final_message"}

        session.on_agent_message({**_im, "message": "thought 1"})
        session.on_agent_message({**_im, "message": "thought 2"})
        session.on_agent_message({**_fm, "message": "result"})

        texts = [r[1] for r in integration.replies]
        assert texts == ["result"]

    def test_final_no_response_dropped(self):
        """NO_RESPONSE in a final message is silently dropped."""
        integration = MockIntegration()
        session = _make_session(integration=integration)
        session.verbosity = Verbosity.SHOW_FINAL
        _fm = {"type": "final_message"}

        session.on_agent_message({**_fm, "message": "NO_RESPONSE"})

        texts = [r[1] for r in integration.replies]
        assert texts == []

    def test_final_multiple_turns(self):
        """Multiple final messages are each sent independently."""
        integration = MockIntegration()
        session = _make_session(integration=integration)
        session.verbosity = Verbosity.SHOW_FINAL
        _im = {"type": "intermediate_message"}
        _fm = {"type": "final_message"}

        session.on_agent_message({**_im, "message": "thinking 1"})
        session.on_agent_message({**_fm, "message": "answer 1"})
        session.on_agent_message({**_im, "message": "thinking 2"})
        session.on_agent_message({**_fm, "message": "answer 2"})

        texts = [r[1] for r in integration.replies]
        assert texts == ["answer 1", "answer 2"]

    def test_context_compaction_warns_user_when_verbose(self):
        """Context compaction sends a warning only in show_intermediate mode."""
        integration = MockIntegration()
        session = _make_session(integration=integration)
        session.verbosity = Verbosity.SHOW_INTERMEDIATE

        session.on_agent_message({"type": "context_compaction"})

        assert len(integration.replies) == 1
        assert "context window compacted" in integration.replies[0][1]
        assert not session.shutdown.is_set()

    def test_context_compaction_silent_when_show_final(self):
        """Context compaction does not message user in show_final mode."""
        integration = MockIntegration()
        session = _make_session(integration=integration)
        session.verbosity = Verbosity.SHOW_FINAL

        session.on_agent_message({"type": "context_compaction"})

        assert len(integration.replies) == 0
        assert not session.shutdown.is_set()
        # Audit log is still recorded even when the user message is suppressed.
        session.audit_log.log.assert_any_call("context_compaction")

    # -- empty final_message notification --

    def test_empty_final_multi_turn_sends_system_message(self):
        """Empty final_message after multi-turn work notifies the user."""
        integration = MockIntegration()
        session = _make_session(integration=integration)
        session.verbosity = Verbosity.SHOW_FINAL
        _fm = {"type": "final_message"}

        session.on_agent_message({**_fm, "message": "", "num_turns": 10})

        assert len(integration.replies) == 1
        _, text = integration.replies[0]
        assert "10 turns" in text

    def test_empty_final_single_turn_no_notification(self):
        """Empty final_message after 1 turn is silent (normal behavior)."""
        integration = MockIntegration()
        session = _make_session(integration=integration)
        session.verbosity = Verbosity.SHOW_FINAL
        _fm = {"type": "final_message"}

        session.on_agent_message({**_fm, "message": "", "num_turns": 1})

        assert len(integration.replies) == 0

    def test_empty_final_show_intermediate_no_notification(self):
        """SHOW_INTERMEDIATE verbosity does not send the notification."""
        integration = MockIntegration()
        session = _make_session(integration=integration)
        session.verbosity = Verbosity.SHOW_INTERMEDIATE
        _fm = {"type": "final_message"}

        session.on_agent_message({**_fm, "message": "", "num_turns": 20})

        assert len(integration.replies) == 0

    def test_error_message_signals_finish(self):
        """Error messages should signal session end."""
        integration = MockIntegration()
        session = _make_session(integration=integration)

        session.on_agent_message({"type": "error", "message": "something broke"})

        assert session.shutdown.is_set()
        assert session.shutdown.signal.reason == "control channel sent an error"
        assert session.shutdown.signal.clean is False
