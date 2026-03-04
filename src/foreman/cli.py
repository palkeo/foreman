import argparse
import importlib
import logging
import signal
import threading
import time
from importlib.metadata import version
from pathlib import Path

from foreman.api import start_api_server
from foreman.config import load_config
from foreman.incus import IncusError, delete_instance
from foreman.session import SessionManager, get_container_prefix

logger = logging.getLogger(__name__)


def main() -> None:
    """An orchestrator for calling & running short-lived LLM tasks."""
    parser = argparse.ArgumentParser(
        prog="foreman",
        description="An orchestrator for calling & running short-lived LLM tasks.",
    )
    parser.add_argument(
        "-V", "--version", action="version", version=f"foreman {version('foreman')}"
    )

    parser.add_argument(
        "-v",
        metavar="LEVEL",
        default="INFO",
        help="Log level (DEBUG, INFO, WARNING, ERROR, CRITICAL)",
    )

    parser.add_argument("--config", type=Path, help="Path to config file", default=None)

    args = parser.parse_args()

    level = getattr(logging, args.v.upper(), None)
    if not isinstance(level, int):
        parser.error(f"Invalid log level: {args.v}")
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    logging.getLogger("urllib3.connectionpool").setLevel(logging.INFO)

    config = load_config(args.config)

    from foreman.audit import recover_session_counter
    from foreman.session import init_session_counter

    init_session_counter(recover_session_counter(config.log_root))

    if not config.integrations:
        parser.error("No integrations configured")

    for entry in config.integrations:
        logger.info("Integration: %s -> profile %s", entry.type, entry.profile)

    from foreman.capabilities import all_capability_types, build_capabilities
    from foreman.channel import ChannelServer

    for name, profile in config.profiles.items():
        caps = build_capabilities(profile, config)
        cap_names = [type(c).name or type(c).__name__ for c in caps]
        logger.info("Profile %s: capabilities = %s", name, cap_names)

    session_manager = SessionManager()
    capability_types = all_capability_types(config)
    api_server = start_api_server(  # noqa: F841
        session_manager, config.server.port, capability_types
    )

    channel_server = ChannelServer(session_manager, config.server.channel_port)
    channel_server.start()
    session_manager.channel_server = channel_server

    # Warn about profiles relying on the ANTHROPIC_API_KEY env var.
    _no_key_profiles = [
        name
        for name, p in config.profiles.items()
        if any(
            cap_cfg.get("type") == "anthropic" and "api_key" not in cap_cfg
            for cap_cfg in p.capabilities.values()
        )
    ]
    if _no_key_profiles:
        import os

        if os.environ.get("ANTHROPIC_API_KEY"):
            logger.warning(
                "anthropic: profile(s) %s have no api_key — falling"
                " back to ANTHROPIC_API_KEY env var",
                ", ".join(_no_key_profiles),
            )
        else:
            parser.error(
                f"Profile(s) {', '.join(_no_key_profiles)} have no api_key"
                " and ANTHROPIC_API_KEY is not set"
            )

    # Verify /dev/kvm exists if any profile requires KVM passthrough.
    _kvm_profiles = [name for name, p in config.profiles.items() if p.kvm]
    if _kvm_profiles and not Path("/dev/kvm").exists():
        parser.error(
            f"Profile(s) {', '.join(_kvm_profiles)} require KVM but"
            " /dev/kvm is not available on the host"
        )

    def _shutdown(signum, frame):
        logger.info("Shutting down, waiting for sessions to finish...")
        # Request graceful shutdown of all active sessions FIRST so that
        # notifications can still be delivered over live integration
        # channels (sandboxed integrations relay via TCP and closing
        # the channel before notifying silently drops the message).
        for session in session_manager.all_sessions():
            session.request_shutdown("foreman shutting down")
        # Now shut down integrations (stops worker containers, closes TCP, etc.).
        for integration in integrations:
            if hasattr(integration, "shutdown"):
                try:
                    integration.shutdown()
                except Exception:
                    logger.warning("Error shutting down integration", exc_info=True)
        # Close the channel server (unblocks any pending recv calls).
        channel_server.shutdown()
        # Wait for session threads to drain, with a fallback timeout
        # for sessions stuck in setup (wait_for_agent, etc.).
        deadline = time.monotonic() + 30
        while session_manager.all_sessions() and time.monotonic() < deadline:
            time.sleep(0.2)
        # Force-stop any sessions that didn't drain in time.
        for session in session_manager.all_sessions():
            name = f"{get_container_prefix()}-{session.name}"
            try:
                delete_instance(name)
            except IncusError:
                logger.warning("Failed to stop container %s", name)
        raise SystemExit(0)

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    threads: list[threading.Thread] = []
    integrations: list = []

    for entry in config.integrations:
        profile = config.profiles[entry.profile]
        module = importlib.import_module(f"foreman.integrations.{entry.type}")
        integration = module.Integration.from_entry(
            config, entry.settings, profile, session_manager
        )
        integrations.append(integration)
        t = threading.Thread(target=integration.run, daemon=True)
        t.start()
        threads.append(t)

    # Block the main thread in a signal-friendly way.  Thread.join()
    # can swallow signals in some environments (e.g. when the process
    # is a child of a shell wrapper).  signal.pause() reliably wakes
    # on SIGTERM/SIGINT so the _shutdown handler always fires.
    while any(t.is_alive() for t in threads):
        signal.pause()
