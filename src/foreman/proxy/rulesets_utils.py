"""Ruleset resolution and periodic hot-reloading.

Provides :func:`resolve_rulesets` (name → rules) and
:func:`maybe_reload_rules` which transparently reloads
``config/rulesets.py`` when it changes on disk, so ruleset edits take
effect without restarting foreman.

The rulesets file lives in the ``config/`` directory at the repository
root (not inside the ``foreman`` Python package), so it is loaded by
``exec()`` rather than ``import``.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from foreman.config import HttpProxyConfig, HttpProxyRule

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Rulesets loading
# ---------------------------------------------------------------------------

_rulesets_path = Path(__file__).resolve().parents[3] / "config" / "rulesets.py"

#: Cached BUILTIN_RULESETS dict, loaded from config/rulesets.py.
_builtin_rulesets: dict | None = None


def _load_builtin_rulesets() -> dict:
    """Load BUILTIN_RULESETS by exec'ing config/rulesets.py."""
    global _builtin_rulesets
    namespace: dict = {}
    source = _rulesets_path.read_text()
    exec(compile(source, str(_rulesets_path), "exec"), namespace)
    _builtin_rulesets = namespace["BUILTIN_RULESETS"]
    return _builtin_rulesets


def get_builtin_rulesets() -> dict:
    """Return the cached BUILTIN_RULESETS, loading on first call."""
    if _builtin_rulesets is None:
        return _load_builtin_rulesets()
    return _builtin_rulesets


# ---------------------------------------------------------------------------
# Periodic reload state
# ---------------------------------------------------------------------------

_RELOAD_INTERVAL = 30  # seconds — check file mtime every 30s

try:
    _last_mtime: float = _rulesets_path.stat().st_mtime
except OSError:
    _last_mtime = 0.0

_last_check: float = 0.0
_version: int = 0
_reload_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def resolve_rulesets(names: tuple[str, ...]) -> tuple[HttpProxyRule, ...]:
    """Expand a tuple of ruleset names into a flat tuple of rules.

    The special name ``"all"`` expands to every built-in ruleset.

    Raises :class:`ValueError` for unknown ruleset names.
    """
    builtin = get_builtin_rulesets()

    result: list[HttpProxyRule] = []
    for name in names:
        if name == "all":
            return sum(builtin.values(), ())
        if name in builtin:
            result.extend(builtin[name])
        else:
            available = ", ".join(sorted(builtin.keys()))
            raise ValueError(
                f"Unknown http_proxy ruleset {name!r}. Available: {available}, all"
            )
    return tuple(result)


# ---------------------------------------------------------------------------
# Hot-reload
# ---------------------------------------------------------------------------


def maybe_reload_rules(config: HttpProxyConfig) -> None:
    """Re-resolve *config.rules* if ``rulesets.py`` was modified on disk.

    Checks the file mtime at most once every :data:`_RELOAD_INTERVAL`
    seconds.  When a change is detected the file is re-exec'd and every
    config that passes through here gets its ``.rules`` re-resolved
    lazily (tracked via a hidden ``_rv`` version stamp on the frozen
    dataclass).
    """
    global _last_check, _last_mtime, _version

    if not config.rulesets:
        return

    now = time.monotonic()
    if now - _last_check >= _RELOAD_INTERVAL:
        with _reload_lock:
            # Re-check inside the lock to avoid double-reload.
            now = time.monotonic()
            if now - _last_check >= _RELOAD_INTERVAL:
                _last_check = now
                try:
                    mtime = _rulesets_path.stat().st_mtime
                except OSError:
                    logger.debug(
                        "Could not stat %s, skipping reload check",
                        _rulesets_path,
                    )
                    return
                if mtime != _last_mtime:
                    _last_mtime = mtime
                    _load_builtin_rulesets()
                    _version += 1
                    logger.info("Rulesets reloaded from disk (v%d)", _version)

    # Re-resolve this config if it's behind the current version.
    # _rv is an internal bookkeeping attribute stamped onto the frozen
    # HttpProxyConfig via object.__setattr__ (same pattern used by the
    # dataclass's own __post_init__).
    if getattr(config, "_rv", 0) != _version:
        new_rules = resolve_rulesets(config.rulesets)
        object.__setattr__(config, "rules", new_rules)
        object.__setattr__(config, "_rv", _version)
