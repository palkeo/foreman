"""Session: the single concept for a container run.

A session ties together the integration request, the container lifecycle,
and the per-run secret used for API authentication.
"""

from __future__ import annotations

import itertools
import json
import logging
import secrets
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from string import Template
from typing import Any, Protocol

from foreman import __commit__, audit, incus
from foreman.capabilities import Capability, SetupContext, build_capabilities
from foreman.channel import ChannelServer, SessionChannel
from foreman.config import Config, ProfileConfig

logger = logging.getLogger(__name__)

_session_counter = itertools.count(1)

PROMPTS_DIR = Path(__file__).parent / "prompts"


def init_session_counter(start: int) -> None:
    """Replace the global session counter to start from *start*."""
    global _session_counter
    _session_counter = itertools.count(start)


def get_container_prefix() -> str:
    """Return the prefix used for container names."""
    return "foreman"


def profile_prompt_notes(
    profile: ProfileConfig,
    capabilities: list[Capability] | None = None,
) -> str:
    """Build extra prompt notes based on profile configuration."""
    notes: list[str] = []
    if not profile.internet:
        notes.append(
            "You do not have internet access. You can do a limited set of"
            " interactions, always through the network gateway."
        )
    if profile.kvm:
        notes.append(
            "/dev/kvm is available in this container for hardware-accelerated"
            " virtualisation. You can run QEMU/KVM virtual machines."
        )
    # Proxy prompt notes (only for internet=False with allowlist rules)
    if not profile.internet and profile.http_proxy.rules:
        notes.append(
            "You can access a whitelist of domains through HTTP_PROXY.\n"
            "They are defined in `rulesets.py` in the foreman config.\n"
            f"You have access to these rulesets: "
            f"{','.join(profile.rulesets)}.\n"
            "If you don't have access to a domain you need: stop, and "
            "propose modifying the rulesets to whitelist what you need."
        )
    for cap in capabilities or []:
        note = cap.prompt_notes()
        if note:
            notes.append(note)
    return "\n".join(notes)


def next_session_name(profile_name: str, integration_name: str) -> str:
    return f"{profile_name}-{integration_name}-{next(_session_counter):x}"


class Message(Protocol):
    """Protocol for messages returned by integrations."""

    def to_json(self) -> dict:
        """Serialize to a JSON-compatible dict for the API response."""
        ...

    def to_agent(self) -> str:
        """Format the message for delivery to the agent."""
        ...


class Integration(Protocol):
    """Protocol that all integrations must satisfy."""

    INTEGRATION_NAME: str
    self_identifier: str

    def send_reply(self, session: Session, content: str) -> None:
        """Post a reply to the source of the session request."""
        ...

    def fetch_context(self, session: Session) -> tuple[list[Message], Any]:
        """Fetch messages and a sync token from the integration source.

        Returns:
            A tuple of (messages, sync_token).
        """
        ...

    def agent_prompt_vars(self, session: Session) -> dict[str, str]:
        """Return template variables for the agent prompt."""
        ...

    def session_start_metadata(self, session: Session) -> dict[str, object]:
        """Return integration-specific metadata for the session_start audit event.

        The returned dict is spread into the audit log entry.  Integrations
        can override this to surface extra data for the dashboard or other
        consumers.

        The default (empty dict) is safe for integrations that have nothing
        extra to log.
        """
        ...

    def on_session_start(self, session: Session) -> None:
        """Called when the agent process has started."""
        ...

    def on_session_end(self, session: Session) -> None:
        """Called when the agent process has finished."""
        ...

    def on_agent_active(self, session: Session) -> None:
        """Called when the agent starts processing (e.g. user message received).

        Used by integrations that expose a "typing" or "working" indicator.
        Default behaviour is a no-op.
        """
        ...

    def on_agent_idle(self, session: Session) -> None:
        """Called when the agent finishes processing (e.g. final reply sent).

        Used by integrations that expose a "typing" or "working" indicator.
        Default behaviour is a no-op.
        """
        ...


class Verbosity(Enum):
    """Controls which phonehome messages are forwarded to the user."""

    SHOW_FINAL = "show_final"
    SHOW_INTERMEDIATE = "show_intermediate"


@dataclass(frozen=True)
class ShutdownSignal:
    """The payload delivered by ShutdownEvent."""

    reason: str
    clean: bool


class ShutdownEvent:
    """Oneshot channel: blocks on wait() until set() delivers a signal.

    First set() wins — subsequent calls are ignored.
    """

    def __init__(self) -> None:
        self.event = threading.Event()
        self.signal: ShutdownSignal | None = None
        self._lock = threading.Lock()

    def set(self, reason: str, *, clean: bool) -> None:
        """Deliver the shutdown signal. First call wins."""
        with self._lock:
            if self.signal is None:
                self.signal = ShutdownSignal(reason=reason, clean=clean)
        self.event.set()

    def wait(self, timeout: float | None = None) -> ShutdownSignal | None:
        """Block until a signal is delivered (or timeout). Returns None on timeout."""
        self.event.wait(timeout)
        return self.signal

    def is_set(self) -> bool:
        return self.event.is_set()


@dataclass
class Session:
    """State for a single container run."""

    name: str
    # Dedup key: only one session can run per key at a time.
    # e.g. ("signal", "dm", "+1234567890") or ("matrix", "!room:example.com").
    key: tuple[str, ...]
    # Opaque handle passed back to integration.send_reply() / fetch_context().
    # e.g. {"room_id": "!abc:example.com"} or {"chat_id": 12345}.
    reply_handle: Any
    integration: Integration
    profile: ProfileConfig
    audit_log: audit.SessionLog
    container_name: str = field(init=False)
    capabilities: list[Capability] = field(default_factory=list)
    # master session secret
    secret: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    created_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    # time.monotonic() deadline for session expiry (set by run_session)
    deadline: float = 0.0
    # original max_runtime value, used for threshold calculation
    original_timeout: int = 0
    # threshold labels already triggered (e.g. "1/10", "1/100")
    crossed_thresholds: set[str] = field(default_factory=set)
    verbosity: Verbosity = Verbosity.SHOW_FINAL
    # number of runtime extensions granted by the user
    runtime_extension_count: int = 0
    # when True, collect full phonehome journal on session end (for tests)
    collect_container_logs: bool = False
    # Channel to the agent container (set by run_session after phone-home).
    channel: SessionChannel | None = None
    # API base URL as seen from the container (set by run_session).
    api_base: str = ""
    # Oneshot shutdown channel: delivers reason + clean flag when the session ends.
    shutdown: ShutdownEvent = field(default_factory=ShutdownEvent, init=False)
    # Accumulated estimated cost from llm_api_call events (USD).
    total_cost_usd: float = field(default=0.0, init=False)
    # Two-phase readiness:
    #
    # _instance_ready — set after phone-home (container running, push_bytes
    #   safe).  Integrations wait on this before relaying files.
    #
    # _ready — set later, when the agent sends its "ready" handshake
    #   (after fetch_context, prompt vars, config push, and agent init).
    #   Gates on_user_message: messages arriving before _ready are queued
    #   in _pending_messages rather than forwarded, because the agent
    #   hasn't received its config/prompt yet.
    #
    # Both are needed: _instance_ready unblocks file I/O while
    # _ready gates message delivery.
    _instance_ready: threading.Event = field(
        default_factory=threading.Event, init=False
    )
    _ready: threading.Event = field(default_factory=threading.Event, init=False)
    _pending_messages: list[Message] = field(default_factory=list, init=False)

    def __post_init__(self) -> None:
        self.container_name = f"{get_container_prefix()}-{self.name}"

    # Avoid leaking secrets in logs.
    def __repr__(self) -> str:
        return f"Session({self.name!r})"

    def start(self, config: Config, session_manager: SessionManager) -> None:
        """Start the session in a background thread."""
        thread = threading.Thread(
            target=run_session,
            args=(self, config, session_manager),
            daemon=True,
        )
        thread.start()

    def rewrite_outgoing(self, text: str) -> str:
        """Apply capability URL rewrites to outgoing text."""
        for cap in self.capabilities:
            text = cap.rewrite_outgoing(text, proxy_base=self.api_base)
        return text

    # -- Callback-based message handling ------------------------------------

    def on_user_message(self, msg: Message) -> None:
        """Called by integrations when a user message arrives.

        Handles commands (``/runtime-extension``, ``/end-session``, etc.)
        centrally.  Regular messages are forwarded to the agent via the
        channel.  Thread-safe — may be called from any thread.
        """
        msg_json = msg.to_json()
        self.audit_log.log("user_message", message=msg_json)

        content = msg_json.get("content", "").strip()

        if _has_command("/runtime-extension", content):
            _handle_runtime_extension(self)
            return

        if _has_command("/verbosity show-intermediate", content):
            self.verbosity = Verbosity.SHOW_INTERMEDIATE
            self.audit_log.log(
                "verbosity",
                verbosity=Verbosity.SHOW_INTERMEDIATE.value,
            )
            text = "👷 Verbosity: show_intermediate."
            self.integration.send_reply(self, text)
            return

        if _has_command("/verbosity show-final", content):
            self.verbosity = Verbosity.SHOW_FINAL
            self.audit_log.log(
                "verbosity",
                verbosity=Verbosity.SHOW_FINAL.value,
            )
            text = "👷 Verbosity: show_final."
            self.integration.send_reply(self, text)
            return

        if _has_command("/end-session", content):
            self.request_shutdown("user request")
            return

        if self._ready.is_set():
            self.integration.on_agent_active(self)
            self.channel.send_message(msg.to_agent())
        else:
            logger.debug("[%s] agent not ready, queuing message", self.name)
            self._pending_messages.append(msg)

    def drain_pending_messages(self) -> list[Message]:
        """Return and clear any messages queued before the agent was ready.

        Called by ``run_session`` after ``_ready`` is set.  The caller
        delivers them after the triggering message to preserve order.
        """
        pending = list(self._pending_messages)
        self._pending_messages.clear()
        return pending

    def on_agent_message(self, msg: dict) -> None:
        """Called by the channel reader thread when the agent sends a message.

        Handles the ready handshake, message routing based on verbosity,
        NO_RESPONSE filtering, and error handling.
        """
        msg_type = msg.get("type", "")

        if msg_type == "ready":
            self._ready.set()
            return

        self.audit_log.log("agent_message", **msg)

        if msg_type == "final_message":
            # Agent turn is complete — signal idle regardless of whether
            # we actually forward the message to the user.
            self.integration.on_agent_idle(self)

            num_turns = msg.get("num_turns") or 0

            if self.verbosity is Verbosity.SHOW_INTERMEDIATE:
                return

            text = (msg.get("message") or "").strip()

            if not text:
                if num_turns > 1:
                    # The agent did multi-turn work but produced an empty
                    # final message.  Notify the user so the session does
                    # not appear stuck.
                    logger.warning(
                        "[%s] empty final_message after %d turns",
                        self.name,
                        num_turns,
                    )
                    self.integration.send_reply(
                        self,
                        f"👷 Agent completed {num_turns} turns of work"
                        " but produced no response.",
                    )
                else:
                    logger.debug("Empty message.")
                return

            if text.endswith("NO_RESPONSE"):
                logger.debug("[%s] Agent opted out of responding", self.name)
                return

            text = self.rewrite_outgoing(text)
            self.integration.send_reply(self, text)

        elif msg_type == "intermediate_message":
            if self.verbosity is not Verbosity.SHOW_INTERMEDIATE:
                return

            thought_text = (msg.get("message") or "").strip()
            if not thought_text:
                return

            if thought_text.endswith("NO_RESPONSE"):
                logger.debug("[%s] Agent opted out of responding", self.name)
                return

            thought_text = self.rewrite_outgoing(thought_text)
            self.integration.send_reply(self, thought_text)

        elif msg_type == "context_compaction":
            self.audit_log.log("context_compaction")
            if self.verbosity is Verbosity.SHOW_INTERMEDIATE:
                self.integration.send_reply(
                    self,
                    f"👷 Session {self.name}: context window compacted by the SDK."
                    " The agent may be confused.",
                )

        elif msg_type == "error":
            error_msg = msg.get("message", "unknown error")
            logger.error("[%s] channel error: %s", self.name, error_msg)
            self.audit_log.log("channel_error", message=error_msg)
            self.shutdown.set("control channel sent an error", clean=False)

    def request_shutdown(self, reason: str) -> None:
        """Request a clean session shutdown and notify the user.

        The first call wins — subsequent calls are ignored.
        """
        if self.shutdown.is_set():
            return
        self.shutdown.set(reason, clean=True)
        reply = f"👷 Session {self.name} shutdown: {reason}"
        self.integration.send_reply(self, reply)
        self.audit_log.log("session_shutdown", reason=reason)

    def _on_channel_closed(self) -> None:
        """Called when the channel's read loop ends (agent disconnected)."""
        logger.debug("[%s] channel closed, no more messages.", self.name)
        self.shutdown.set("control channel got closed", clean=False)


class SessionManager:
    """Thread-safe mapping from per-run secret to Session."""

    channel_server: ChannelServer | None = None

    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    def register(self, session: Session) -> None:
        """Assign a secret and store the session."""
        with self._lock:
            self._sessions[session.secret] = session
        logger.info("Session registered: %s", session.name)

    def get_session(self, secret: str) -> Session | None:
        with self._lock:
            return self._sessions.get(secret)

    def all_sessions(self) -> list[Session]:
        with self._lock:
            return list(self._sessions.values())

    def known_secret_prefixes(self) -> list[str]:
        """Return truncated secret prefixes for debug logging."""
        with self._lock:
            return [k[:3] + "..." for k in self._sessions]

    def destroy_session(self, secret: str) -> None:
        with self._lock:
            session = self._sessions.pop(secret, None)
        if session is not None:
            logger.info("Session destroyed: %s", session.name)


# ---------------------------------------------------------------------------
# Message loop helpers
# ---------------------------------------------------------------------------


def _check_timeout_thresholds(session: Session, remaining: float) -> None:
    """Send threshold-based timeout warnings (1/10, 1/100 of original)."""
    if session.original_timeout <= 0:
        return
    for label, fraction in (("1/100", 100), ("1/10", 10)):
        threshold_secs = session.original_timeout / fraction
        if remaining <= threshold_secs and label not in session.crossed_thresholds:
            session.crossed_thresholds.add(label)
            if session.channel is not None:
                session.channel.send_timeout_warning(int(remaining))
            session.audit_log.log(
                "timeout_warning", threshold=label, remaining=int(remaining)
            )
            return
        elif remaining > threshold_secs:
            session.crossed_thresholds.discard(label)


def _has_command(command, content):
    """Handle messages that may be wrapped in HTML tags like <p>message</p>."""
    return command in content and len(content) < len(command) * 2


def _handle_runtime_extension(session: Session) -> None:
    """Process a user-requested runtime extension."""
    max_ext = session.profile.max_runtime_extensions
    if session.runtime_extension_count >= max_ext:
        notice = f"👷 Extension denied — maximum of {max_ext} extensions reached."
        session.integration.send_reply(session, notice)
        session.audit_log.log(
            "runtime_extension",
            granted=False,
            reason="max_runtime_extensions_reached",
            count=session.runtime_extension_count,
        )
        return

    session.runtime_extension_count += 1
    session.deadline = time.monotonic() + session.original_timeout
    # Reset threshold warnings so they fire again in the new window.
    session.crossed_thresholds.clear()
    remaining = int(session.deadline - time.monotonic())

    notice = (
        f"👷 Runtime extended ({session.runtime_extension_count}/{max_ext})."
        f" New deadline in {remaining}s."
    )
    session.integration.send_reply(session, notice)
    # Inform the agent of the new time budget.
    if session.channel is not None:
        session.channel.send_message(
            f"👷 Session runtime has been extended by the user."
            f" You now have ~{remaining}s remaining"
            f" ({session.runtime_extension_count}/{max_ext} extensions used)."
        )
    session.audit_log.log(
        "runtime_extension",
        granted=True,
        count=session.runtime_extension_count,
        new_remaining=remaining,
    )


# ---------------------------------------------------------------------------
# Deadline watcher
# ---------------------------------------------------------------------------


def _start_deadline_watcher(session: Session) -> None:
    """Spawn a daemon thread that fires timeout warnings and shutdown."""

    def _watcher() -> None:
        while not session.shutdown.is_set():
            remaining = session.deadline - time.monotonic()
            if remaining <= 0:
                session.audit_log.log("timeout", container=session.container_name)
                session.shutdown.set("session timed out", clean=False)
                return
            _check_timeout_thresholds(session, remaining)
            # Sleep until the next interesting point, but wake up every
            # second to check for deadline changes (e.g. extensions).
            session.shutdown.wait(timeout=min(remaining, 1.0))

    t = threading.Thread(target=_watcher, daemon=True, name=f"deadline-{session.name}")
    t.start()


# ---------------------------------------------------------------------------
# Session end: log collection & crash notification
# ---------------------------------------------------------------------------


def _handle_session_end(session: Session) -> None:
    """Collect logs and notify the user if the session crashed."""
    signal = session.shutdown.signal
    is_crash = signal is not None and not signal.clean

    if is_crash or session.collect_container_logs:
        cmd = [
            "journalctl",
            "-u",
            "foreman-phonehome",
            "--no-pager",
        ]
        if not session.collect_container_logs:
            cmd += ["-n", "200"]
        try:
            result = incus.exec_command(session.container_name, cmd, timeout=10)
            journal = (result.stdout or "") + (result.stderr or "")
            session.audit_log.log("phonehome_logs", logs=journal.strip())
        except Exception as e:
            session.audit_log.log(
                "phonehome_logs",
                logs="errored",
                error=str(e),
            )
            logger.exception(
                "[%s] failed to collect journalctl logs",
                session.name,
            )

    if is_crash:
        session.integration.send_reply(
            session,
            f"👷 Session {session.name} crashed: {signal.reason}. "
            "Container/VM logs saved in audit logs: event='phonehome_logs'",
        )




# ---------------------------------------------------------------------------
# Instance setup
# ---------------------------------------------------------------------------


def setup_instance(session: Session, config: Config) -> tuple[str, SetupContext]:
    """Create, start, and configure the instance (container or VM) for a session.

    Builds capabilities, creates the instance from the template, runs
    pre/post-start hooks, sets up network restrictions and the MITM CA.

    Returns ``(bridge_ip, setup_context)``.
    """
    from foreman.proxy.ca import CA_CONTAINER_PATH, get_ca

    container_name = session.container_name

    session.capabilities = build_capabilities(session.profile, config)

    bridge = incus.get_template_bridge(session.profile.template)
    bridge_ip = incus.get_bridge_ip(bridge)

    logger.debug(
        "Creating instance %s from template %s",
        container_name,
        session.profile.template,
    )
    incus.create_instance(session.profile.template, container_name)

    session.api_base = f"http://{bridge_ip}:{config.server.port}"
    ctx = SetupContext(
        bridge_ip=bridge_ip,
        session=session,
        config=config,
    )

    for cap in session.capabilities:
        cap.pre_start_container(ctx)

    # Pass through /dev/kvm for nested virtualisation.  VMs already have
    # /dev/kvm from the host, so this is only needed for containers that
    # need to run VMs (e.g. via QEMU/KVM).
    if session.profile.kvm and not incus.is_vm(container_name):
        incus.add_unix_char_device(container_name, "kvm", "/dev/kvm")

    incus.harden_nic(container_name)

    incus.start_instance(container_name)
    incus.wait_for_agent(container_name, config.incus.timeout)
    incus.wait_for_network(container_name, config.incus.timeout)

    if not session.profile.internet:
        acl_name = incus.ensure_profile_acl(session.profile.name, bridge)
        # Add ACL rules for capabilities that need direct network access.
        for cap in session.capabilities:
            for host, port in cap.network_allows():
                incus.add_acl_egress_rule(acl_name, host, port)
        incus.restrict_network(container_name, acl_name)
        incus.block_dns(container_name)

    # --- Core proxy setup (always-on) ---
    # Push the MITM CA cert and update the container's trust store
    # so all HTTPS traffic can flow through the transparent proxy.
    ca = get_ca()
    incus.push_bytes(
        container_name,
        ca.ca_cert_pem,
        CA_CONTAINER_PATH,
        mode="0644",
    )
    result = incus.exec_command(
        container_name,
        ["update-ca-certificates"],
        timeout=30,
    )
    if result.returncode != 0:
        logger.warning(
            "update-ca-certificates failed in %s: %s",
            container_name,
            result.stderr,
        )

    # Run capability post-start hooks
    for cap in session.capabilities:
        cap.post_start_container(ctx)

    return bridge_ip, ctx


# ---------------------------------------------------------------------------
# Session lifecycle
# ---------------------------------------------------------------------------


def run_session(
    session: Session,
    config: Config,
    session_manager: SessionManager,
) -> None:
    """Run a full session lifecycle in a worker thread.

    1. Register session, create container, wait for phone-home
    2. Send config with prompt + history
    3. Start deadline watcher, notify integration
    4. Wait for session to end (shutdown event)
    5. Clean up session + container
    """
    container_name = session.container_name
    channel_server = session_manager.channel_server
    ctx: SetupContext | None = None
    session.audit_log.log(
        "session_start",
        name=session.name,
        commit=__commit__,
        integration_name=session.integration.INTEGRATION_NAME,
        self_identifier=session.integration.self_identifier,
        key=list(session.key),
        template=session.profile.template,
        max_runtime=session.profile.max_runtime,
        **session.integration.session_start_metadata(session),
    )
    try:
        session_manager.register(session)

        session.deadline = time.monotonic() + session.profile.max_runtime
        session.original_timeout = session.profile.max_runtime

        bridge_ip, ctx = setup_instance(session, config)

        # Register callbacks before pushing the secret so that the channel
        # server can wire them in as soon as the container connects.
        channel_server.register_callbacks(
            session.secret,
            on_message=session.on_agent_message,
            on_close=session._on_channel_closed,
        )

        secret_data = json.dumps(
            {
                "secret": session.secret,
                "host": bridge_ip,
                "port": channel_server.port,
            }
        )
        incus.push_bytes(
            container_name, secret_data.encode(), "/etc/foreman-secret", mode="0644"
        )

        logger.debug(
            "Waiting for phone-home from %s (timeout=%ds)",
            container_name,
            config.incus.timeout,
        )
        session.channel = channel_server.wait_for_connection(
            session.secret,
            timeout=config.incus.timeout,
        )

        # Container is up and connected — push_bytes is now safe.
        # Signal this BEFORE fetch_context / agent_prompt_vars, which use
        # _send_request on the sandboxed integration and need the worker
        # run-loop to be unblocked.
        session._instance_ready.set()

        # Build environment and prompt
        from foreman.proxy.ca import CA_CONTAINER_PATH

        proxy_url = f"http://{session.secret}:x@{bridge_ip}:{config.server.port}"
        ca_path = CA_CONTAINER_PATH

        # Collect hosts from allow_egress capabilities so HTTP clients
        # bypass the proxy for directly-reachable IPs (ACL-whitelisted).
        no_proxy_entries = [bridge_ip, "127.0.0.1", "localhost"]
        for cap in session.capabilities:
            for host, _port in cap.network_allows():
                if host not in no_proxy_entries:
                    no_proxy_entries.append(host)
        no_proxy = ",".join(no_proxy_entries)

        agent_env = {
            "FOREMAN_API_URL": session.api_base,
            "SECRET": session.secret,
            "FOREMAN_SESSION_URL": f"{session.api_base}/session",
            # Always-on proxy env vars
            "HTTP_PROXY": proxy_url,
            "HTTPS_PROXY": proxy_url,
            "http_proxy": proxy_url,
            "https_proxy": proxy_url,
            "NO_PROXY": no_proxy,
            "no_proxy": no_proxy,
            "PIP_CERT": ca_path,
            "CARGO_HTTP_CAINFO": ca_path,
            "NODE_EXTRA_CA_CERTS": ca_path,
            "REQUESTS_CA_BUNDLE": ca_path,
            "SSL_CERT_FILE": ca_path,
            "CURL_CA_BUNDLE": ca_path,
        }
        for cap in session.capabilities:
            agent_env.update(cap.env_vars(ctx))

        template = Template((PROMPTS_DIR / "agent_prompt.txt").read_text())
        prompt_vars = session.integration.agent_prompt_vars(session)
        prompt_vars["persona"] = session.profile.persona
        prompt_vars["session_name"] = session.name
        prompt_vars["profile_notes"] = profile_prompt_notes(
            session.profile, session.capabilities
        )
        agent_prompt = template.substitute(prompt_vars)
        session.audit_log.log("prompt", prompt=agent_prompt)

        # Fetch conversation history and push as a file (agent reads on demand).
        msgs, _fetch_token = session.integration.fetch_context(session)

        context_json = json.dumps([m.to_json() for m in msgs], indent=2)
        incus.push_bytes(
            container_name,
            context_json.encode(),
            "/etc/context.json",
            mode="0644",
        )

        # Send config to container
        session.channel.send_config(
            system_prompt=agent_prompt,
            env=agent_env,
        )

        # Wait for ready (the channel reader delivers it via on_agent_message
        # which sets _ready).
        if not session._ready.wait(timeout=30):
            raise TimeoutError("Container did not send ready signal")

        # Start deadline watcher thread.
        _start_deadline_watcher(session)

        # _ready is now set, so on_user_message will forward directly.
        # Drain any messages that arrived during boot; deliver them after
        # on_session_start so the triggering message comes first.
        pending = session.drain_pending_messages()

        session.integration.on_session_start(session)

        if pending:
            session.integration.on_agent_active(session)
        for msg in pending:
            logger.debug(
                "[%s] flushing message queued during boot: %s",
                session.name,
                msg.to_agent()[:200],
            )
            session.channel.send_message(msg.to_agent())

        try:
            # Block until the session ends.
            session.shutdown.wait()
        finally:
            _handle_session_end(session)

    except Exception:
        logger.exception("Session failed: %s", session.name)
        session.audit_log.log(
            "session_end", reason="error", error=traceback.format_exc()
        )
        try:
            session.integration.send_reply(
                session,
                "👷 Sorry, internal error while processing your request.",
            )
        except Exception:
            logger.exception("Failed to send error reply")

    else:
        session.audit_log.log("session_end", reason="completed")

    finally:
        # Ensure _instance_ready is set even on failure, so integrations
        # that block on it don't hang for the full timeout.
        session._instance_ready.set()
        if ctx is not None:
            for cap in session.capabilities:
                try:
                    cap.on_session_end(ctx)
                except Exception:
                    logger.debug(
                        "[%s] %s.on_session_end failed",
                        session.name,
                        type(cap).__name__,
                        exc_info=True,
                    )
        try:
            session.integration.on_session_end(session)
        except Exception:
            logger.exception("[%s] on_session_end failed", session.name)
        try:
            incus.delete_instance(container_name)
        except Exception:
            logger.debug("Container %s already stopped or missing", container_name)
        if channel_server:
            channel_server.remove_channel(session.secret)
        if session.secret:
            session_manager.destroy_session(session.secret)
        session.audit_log.close()
        logger.debug("Session finished: %s", session.name)
