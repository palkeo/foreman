"""Reusable FakeIntegration for tests.

Satisfies the Integration protocol from foreman.session with no-op or
stub implementations.  Captures replies as plain strings.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from foreman.api import start_api_server
from foreman.audit import SessionLog
from foreman.channel import ChannelServer
from foreman.config import (
    Config,
    IncusConfig,
    ProfileConfig,
    ServerConfig,
    load_config,
)
from foreman.session import Session, SessionManager, Verbosity, run_session


@dataclass(frozen=True)
class FakeMessage:
    """A message satisfying the session.Message protocol."""

    content: str
    author: str = "user"
    timestamp: str = ""

    def to_json(self) -> dict:
        return {
            "author": self.author,
            "timestamp": self.timestamp,
            "content": self.content,
        }

    def to_agent(self) -> str:
        return f"[{self.author}] {self.content}"


def get_first_profile() -> ProfileConfig:
    """Return the first profile from the default config file."""
    config = load_config()
    return next(iter(config.profiles.values()))


def get_capability_config(cap_type: str) -> dict:
    """Return the raw config dict for the first capability of the given type.

    Searches all profiles for a capability entry matching *cap_type*
    and returns a copy of its config dict (with the ``type`` key removed).
    """
    config = load_config()
    for profile in config.profiles.values():
        for _name, cfg in profile.capabilities.items():
            if cfg.get("type") == cap_type:
                out = dict(cfg)
                out.pop("type", None)
                return out
    raise RuntimeError(f"No capability of type {cap_type!r} in any profile")


def get_capabilities(*cap_types: str) -> dict[str, dict[str, Any]]:
    """Build a capabilities dict for ProfileConfig from the loaded config.

    Searches all profiles for capability entries matching the requested
    types and returns them in the ``{"name": {"type": ..., ...}}`` format
    expected by ``ProfileConfig.capabilities``.
    """
    config = load_config()
    result: dict[str, dict[str, Any]] = {}
    found_types: set[str] = set()
    for profile in config.profiles.values():
        for cap_name, cap_cfg in profile.capabilities.items():
            cap_type = cap_cfg.get("type")
            if cap_type in cap_types and cap_type not in found_types:
                result[cap_name] = dict(cap_cfg)
                found_types.add(cap_type)
    missing = set(cap_types) - found_types
    if missing:
        raise RuntimeError(f"No capabilities of types {missing!r} in any profile")
    return result


class FakeIntegration:
    """Minimal Integration that records replies as strings."""

    INTEGRATION_NAME = "fake"

    def __init__(
        self,
        task_text: str = "",
        stop_when=None,
        context_messages: list[FakeMessage] | None = None,
    ) -> None:
        self.self_identifier = "bot@test.com"
        self.replies: list[str] = []
        self._task_text = task_text
        self._task_delivered = False
        self._stop_when = stop_when  # callable(str) -> bool
        self._context_messages = context_messages or []

    def send_reply(self, session, content: str) -> None:
        self.replies.append(content)
        if self._stop_when is not None and self._stop_when(content):
            # Signal the session to shut down so integration tests
            # don't wait for the full max_runtime.
            session.request_shutdown("stop_when triggered")

    def fetch_context(self, session):
        return self._context_messages, "0"

    def agent_prompt_vars(self, session):
        return {"integration_prompt": ""}

    def session_start_metadata(self, session):
        return {}

    def on_session_start(self, session) -> None:
        # Deliver the task text as a user message once the session starts.
        if self._task_text and not self._task_delivered:
            self._task_delivered = True
            session.on_user_message(FakeMessage(content=self._task_text))

    def on_session_end(self, session) -> None:
        pass

    def on_agent_active(self, session) -> None:
        pass

    def on_agent_idle(self, session) -> None:
        pass


TEMPLATE_NAME = "foreman-template-anthropic"
OPENCODE_TEMPLATE_NAME = "foreman-template-opencode"


def run_agent_task(
    *,
    task_text: str,
    profile: ProfileConfig,
    session_name: str,
    stop_when=None,
    verbosity: Verbosity = Verbosity.SHOW_FINAL,
    context_messages: list[FakeMessage] | None = None,
    data_root: Path | None = None,
    key: tuple[str, ...] = ("test",),
) -> list[str]:
    """Run a real agent in a container and return its replies.

    Handles all the boilerplate: API server, channel server, session
    manager, config, session creation, run_session, and cleanup.

    *context_messages*, if given, are serialized to ``/etc/context.json``
    inside the container — the same file that holds conversation history
    in real integration sessions.

    *data_root*, if given, overrides the default foreman data directory.
    Useful for testing features that persist state (e.g. memory).

    *key* is the session dedup key (default: ``("test",)``).
    """
    integration = FakeIntegration(
        task_text=task_text,
        stop_when=stop_when,
        context_messages=context_messages,
    )
    session_manager = SessionManager()

    api_server = start_api_server(session_manager, 0)
    api_port = api_server.server_address[1]

    channel_server = ChannelServer(session_manager, port=0)
    channel_server.start()
    session_manager.channel_server = channel_server

    try:
        config_kwargs: dict[str, Any] = {
            "profiles": {"test": profile},
            "integrations": [],
            "incus": IncusConfig(timeout=120),
            "server": ServerConfig(port=api_port, channel_port=channel_server.port),
        }
        if data_root is not None:
            config_kwargs["data_root"] = data_root
        config = Config(**config_kwargs)
        session = Session(
            name=session_name,
            key=key,
            reply_handle=None,
            integration=integration,
            profile=profile,
            audit_log=SessionLog(session_name),
        )
        session.verbosity = verbosity
        session.collect_container_logs = True

        run_session(session, config, session_manager)
    finally:
        channel_server.shutdown()
        api_server.shutdown()

    return integration.replies
