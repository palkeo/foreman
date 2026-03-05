"""Python configuration loading for Foreman."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path("config")


@dataclass(frozen=True)
class IncusConfig:
    timeout: int = 60

@dataclass(frozen=True)
class ForgejoConfig:
    url: str
    user: str
    token: str

    # Avoid leaking secrets in logs.
    def __repr__(self) -> str:
        return f"ForgejoConfig({self.url!r}, {self.user!r})"

@dataclass(frozen=True)
class AnthropicConfig:
    api_key: str | None = None
    upstream_url: str = "https://api.anthropic.com"

    # Avoid leaking secrets in logs.
    def __repr__(self) -> str:
        return "AnthropicConfig(**)"

    def get_api_key(self) -> str:
        """Return the API key from config or ANTHROPIC_API_KEY env var."""
        if self.api_key is not None:
            return self.api_key
        env_key = os.environ.get("ANTHROPIC_API_KEY", "")
        if env_key:
            return env_key
        raise RuntimeError(
            "No Anthropic API key: set api_key in the config file"
            " or the ANTHROPIC_API_KEY environment variable"
        )


@dataclass(frozen=True)
class OpenAIConfig:
    """Configuration for an OpenAI-compatible LLM gateway (e.g. LiteLLM)."""

    api_key: str = ""
    base_url: str = ""  # LiteLLM gateway URL, e.g. "http://litellm:4000/v1"
    model: str = ""  # model identifier, e.g. "openai/chatgpt-4o-latest"

    # Avoid leaking secrets in logs.
    def __repr__(self) -> str:
        return f"OpenAIConfig(base_url={self.base_url!r}, model={self.model!r})"


def _domain_glob_to_regex(pattern: str) -> str:
    """Convert a domain glob pattern to a regex string for fullmatch.

    Only ``*`` and ``?`` are special:

    * ``*`` → ``[a-z0-9-]*``  (zero or more label characters, does NOT match dots)
    * ``?`` → ``[a-z0-9-]``   (exactly one label character, does NOT match dots)

    Because wildcards do not match dots, ``*.example.com`` matches
    ``sub.example.com`` but **not** ``a.b.example.com``.

    All other characters are regex-escaped.
    """
    parts: list[str] = []
    for ch in pattern:
        if ch == "*":
            parts.append("[a-z0-9-]*")
        elif ch == "?":
            parts.append("[a-z0-9-]")
        else:
            parts.append(re.escape(ch))
    return "".join(parts)


@dataclass(frozen=True)
class HttpProxyRule:
    """A single domain allow rule for the HTTP proxy.

    The ``domain_glob`` field supports simple glob patterns:

    * ``*`` matches zero or more label characters (``[a-z0-9-]``), **not** dots
    * ``?`` matches exactly one label character, **not** dots

    Because wildcards do not cross dot boundaries, ``*.example.com``
    matches ``sub.example.com`` but not ``a.b.example.com``.

    Examples::

        domain_glob="*.example.com"      # matches sub.example.com (NOT a.b.example.com)
        domain_glob="cdn?.cdn.net"        # matches cdn1.cdn.net, cdna.cdn.net
        domain_glob="exact.example.com"   # literal match (no wildcards)
    """

    domain_glob: str
    path_regex: str = ".+"  # e.g. r"/\w+/\w+/git-upload-pack" — fullmatch
    methods: frozenset[str] = frozenset(("GET", "HEAD"))  # default: read-only
    # Extra headers to forward for this rule, in addition to the global
    # ALLOWED_REQUEST_HEADERS.  Lowercase header names.
    extra_headers: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        # Accept a list of methods and convert to uppercase frozenset.
        if isinstance(self.methods, list):
            object.__setattr__(
                self, "methods", frozenset(m.upper() for m in self.methods)
            )
        # Accept a list of extra_headers and convert to lowercase frozenset.
        if isinstance(self.extra_headers, list):
            object.__setattr__(
                self, "extra_headers", frozenset(h.lower() for h in self.extra_headers)
            )
        if "host" in self.extra_headers:
            raise ValueError(
                f"HttpProxyRule for {self.domain_glob}: 'host' must not appear"
                " in extra_headers — it is unconditionally set to the"
                " target domain by the proxy"
            )
        assert self.path_regex
        try:
            compiled = re.compile(self.path_regex)
        except re.error as e:
            raise ValueError(
                f"HttpProxyRule for {self.domain_glob}: invalid path_regex"
                f" {self.path_regex!r}: {e}"
            ) from e
        object.__setattr__(self, "path_regex_compiled", compiled)

        # Compile domain glob pattern (works for both wildcard and literal domains).
        object.__setattr__(
            self,
            "domain_compiled",
            re.compile(_domain_glob_to_regex(self.domain_glob)),
        )


@dataclass(frozen=True)
class HttpProxyConfig:
    """Always-on MITM HTTP forward proxy configuration.

    Constructed automatically from the profile's top-level ``rulesets``
    field.  Built-in rulesets are defined in ``config.rulesets``.

    The resolved rules are stored in ``rules`` (read-only, computed from
    *rulesets* at construction time).
    """

    rulesets: tuple[str, ...] | str = ()
    #: Resolved rules — populated automatically from *rulesets*.
    rules: tuple[HttpProxyRule, ...] = ()

    def __post_init__(self) -> None:
        # Accept "all" as a string shorthand, or a list of names.
        if isinstance(self.rulesets, str):
            object.__setattr__(self, "rulesets", (self.rulesets,))
        elif isinstance(self.rulesets, list):
            object.__setattr__(self, "rulesets", tuple(self.rulesets))

        # Resolve rulesets into rules.
        if self.rulesets:
            from foreman.proxy.rulesets_utils import resolve_rulesets

            object.__setattr__(
                self,
                "rules",
                resolve_rulesets(self.rulesets),
            )


@dataclass(frozen=True)
class MountConfig:
    """Configuration for a bind-mount into the container."""

    source: str
    dest: str
    prompt: str
    read_only: bool

    def __post_init__(self) -> None:
        # Expand ~ in source paths — Incus requires absolute paths.
        object.__setattr__(self, "source", str(Path(self.source).expanduser()))


@dataclass(frozen=True)
class ProfileConfig:
    template: str
    name: str = ""
    persona: str = "You are Foreman, an AI assistant."

    #: When ``internet=False`` (the default), the container has no route to the
    #: public internet.  The only network path out is the Incus bridge to the
    #: foreman host, so all traffic *must* go through ``HTTP_PROXY``/
    #: ``HTTPS_PROXY``.  Even if the agent unsets those env vars, direct
    #: connections to external IPs simply fail — there is no route.  The proxy
    #: allowlist and capability matching are therefore a second layer on top of
    #: network-level isolation: the container cannot bypass the proxy.
    #:
    #: When ``internet=True``, the container has a default route to the
    #: internet and the proxy acts in passthrough mode for unmatched domains.
    #: The proxy still intercepts capability-matched traffic (for credential
    #: injection and logging), but it cannot *enforce* that all traffic flows
    #: through it — the agent could bypass it by connecting directly.  Audit
    #: logging of non-proxy traffic would be lost in that case.
    internet: bool = False

    # /dev/kvm passthrough; only needed for containers. VMs always have it.
    kvm: bool = False

    max_runtime: int = 3600
    max_runtime_extensions: int = 5

    rulesets: tuple[str, ...] | str = ()

    mounts: tuple[MountConfig, ...] = ()
    #: Named capability instances — ``{"name": {"type": "...", ...}}``.
    capabilities: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Always-on HTTP proxy config — constructed from ``rulesets``.
    http_proxy: HttpProxyConfig = field(default_factory=HttpProxyConfig)


@dataclass(frozen=True)
class ServerConfig:
    port: int = 8080
    channel_port: int = 0  # 0 = OS-assigned


@dataclass(frozen=True)
class IntegrationEntry:
    type: str
    profile: str
    settings: dict[str, Any] = field(default_factory=dict)

    # Avoid leaking secrets in logs.
    def __repr__(self) -> str:
        return f"IntegrationEntry({self.type!r}, profile={self.profile!r})"


@dataclass(frozen=True)
class Config:
    profiles: dict[str, ProfileConfig]
    integrations: list[IntegrationEntry]
    incus: IncusConfig = field(default_factory=IncusConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    data_root: Path = field(
        default_factory=lambda: Path("~/.local/share/foreman").expanduser()
    )

    @property
    def log_root(self) -> Path:
        """Session logs directory: {data_root}/logs."""
        return self.data_root / "logs"


def _parse_profile(name: str, value: dict) -> ProfileConfig:
    """Parse a single profile dict into a ProfileConfig."""
    if "template" not in value:
        raise KeyError(f"Missing required field 'template' in profile '{name}'")
    kwargs: dict[str, Any] = {"template": value["template"], "name": name}
    for key in ("persona", "internet", "kvm", "max_runtime", "max_runtime_extensions"):
        if key in value:
            kwargs[key] = value[key]
    # Rulesets live at the top level of the profile definition.
    if "rulesets" in value:
        raw_rs = value["rulesets"]
        # Normalize to tuple (accept string shorthand or list).
        if isinstance(raw_rs, str):
            rs = (raw_rs,)
        elif isinstance(raw_rs, list):
            rs = tuple(raw_rs)
        else:
            rs = raw_rs
        if kwargs.get("internet"):
            raise ValueError(
                f"Profile '{name}' has both internet=True and rulesets={rs!r}. "
                f"Rulesets are meaningless with internet=True (all traffic is "
                f"allowed). Remove rulesets or set internet=False."
            )
        kwargs["rulesets"] = rs
        kwargs["http_proxy"] = HttpProxyConfig(rulesets=rs)
    mounts = value.get("mount", [])
    if mounts:
        kwargs["mounts"] = tuple(MountConfig(**m) for m in mounts)
    # Capabilities: dict of name -> {"type": "...", ...}
    if "capabilities" in value:
        caps = value["capabilities"]
        if not isinstance(caps, dict):
            raise ValueError(f"'capabilities' in profile '{name}' must be a dict")
        # Validate each entry has a 'type' key.
        for cap_name, cap_cfg in caps.items():
            if "type" not in cap_cfg:
                raise KeyError(
                    f"Missing 'type' in capability '{cap_name}' of profile '{name}'"
                )
        kwargs["capabilities"] = caps
    return ProfileConfig(**kwargs)


def _build_config(raw: dict) -> Config:
    """Build a Config from a raw dict.

    Required keys: profiles, integrations.
    Optional keys: server, incus, logging.
    """
    # -- Optional sections -----------------------------------------------------
    logging_raw = raw.get("logging", {})
    if "data_root" in logging_raw:
        data_root = Path(logging_raw["data_root"]).expanduser()
    else:
        data_root = None  # use Config default
    server_cfg = ServerConfig(**raw.get("server", {}))
    incus_cfg = IncusConfig(**raw.get("incus", {}))

    # -- Profiles (required, at least one) -------------------------------------
    if "profiles" not in raw:
        raise KeyError("Missing required 'profiles' in config")
    profiles_raw = raw["profiles"]
    if not isinstance(profiles_raw, dict):
        raise ValueError("'profiles' must be a dict")

    profiles: dict[str, ProfileConfig] = {}
    for profile_name, value in profiles_raw.items():
        if not isinstance(value, dict):
            continue
        if not profile_name:
            raise KeyError("Empty profile name in config")
        profiles[profile_name] = _parse_profile(profile_name, value)

    if not profiles:
        raise KeyError("At least one profile must be configured")

    # -- Integrations (required) -----------------------------------------------
    if "integrations" not in raw:
        raise KeyError("Missing required 'integrations' in config")
    integration_list = raw["integrations"]
    if not isinstance(integration_list, list):
        raise ValueError("'integrations' must be a list")

    integrations: list[IntegrationEntry] = []
    for i, entry in enumerate(integration_list):
        int_type = entry.get("type")
        if not int_type:
            raise KeyError(f"Missing 'type' in integrations entry {i}")
        if not int_type.isidentifier():
            raise ValueError(
                f"Integration type must be a valid Python identifier, got '{int_type}'"
            )
        int_profile = entry.get("profile")
        if not int_profile:
            raise KeyError(f"Missing 'profile' in integrations entry {i}")
        if int_profile not in profiles:
            raise ValueError(
                f"Integration entry {i} references unknown profile '{int_profile}'"
            )

        settings = {k: v for k, v in entry.items() if k not in ("type", "profile")}

        integrations.append(
            IntegrationEntry(
                type=int_type,
                profile=int_profile,
                settings=settings,
            )
        )

    kwargs: dict[str, Any] = {
        "profiles": profiles,
        "integrations": integrations,
        "incus": incus_cfg,
        "server": server_cfg,
    }
    if data_root is not None:
        kwargs["data_root"] = data_root
    return Config(**kwargs)


def load_config(path: Path | None = None) -> Config:
    """Load configuration from a Python file or directory.

    The config can be either a single ``.py`` file or a directory
    containing an ``__init__.py``.  In both cases, the code is executed
    with ``exec()`` and is expected to define top-level variables
    ``profiles`` and ``integrations`` (required), and optionally
    ``server``, ``incus``, ``logging``.

    When *path* is a directory, the directory is temporarily added to
    ``sys.path`` so that its sub-modules (e.g. ``secrets.py``,
    ``profiles.py``) can be imported by the config code.

    Args:
        path: Path to config file or directory.
              Defaults to ./config (repo-relative).

    Returns:
        Parsed Config object.

    Raises:
        FileNotFoundError: If config file does not exist.
        KeyError: If required fields are missing.
        ValueError: If config values are invalid.
    """
    import sys

    if path is None:
        path = DEFAULT_CONFIG_PATH
    path = path.expanduser()

    if path.is_dir():
        config_file = path / "__init__.py"
        config_dir = str(path)
    else:
        config_file = path
        config_dir = str(path.parent)

    source = config_file.read_text()
    namespace: dict[str, Any] = {}

    # Add config directory to sys.path so sub-modules can be imported.
    sys.path.insert(0, config_dir)
    try:
        exec(compile(source, str(config_file), "exec"), namespace)
    except Exception as exc:
        raise ValueError(f"Error executing config file {config_file}: {exc}") from exc
    finally:
        if config_dir in sys.path:
            sys.path.remove(config_dir)

    return _build_config(namespace)
