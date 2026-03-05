"""Tests for rulesets_utils: resolve_rulesets and hot-reload."""

from __future__ import annotations

import time
from unittest.mock import patch

import pytest

from foreman.config import HttpProxyConfig, HttpProxyRule
from foreman.proxy import rulesets_utils
from foreman.proxy.rulesets_utils import (
    maybe_reload_rules,
    resolve_rulesets,
)

# ---------------------------------------------------------------------------
# resolve_rulesets
# ---------------------------------------------------------------------------


class TestResolveRulesets:
    def test_single_ruleset(self):
        rules = resolve_rulesets(("pypi",))
        assert len(rules) == 2
        assert all(isinstance(r, HttpProxyRule) for r in rules)
        domains = {r.domain_glob for r in rules}
        assert "pypi.org" in domains
        assert "files.pythonhosted.org" in domains

    def test_all_shorthand(self):
        rules = resolve_rulesets(("all",))
        assert len(rules) >= 4  # "all" should expand to all rulesets

    def test_multiple_rulesets(self):
        rules = resolve_rulesets(("pypi", "github"))
        domains = {r.domain_glob for r in rules}
        assert "pypi.org" in domains
        assert "github.com" in domains

    def test_unknown_raises(self):
        with pytest.raises(ValueError, match="Unknown http_proxy ruleset"):
            resolve_rulesets(("nonexistent",))


# ---------------------------------------------------------------------------
# maybe_reload_rules
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_reload_state():
    """Reset module-level reload state between tests."""
    orig_last_check = rulesets_utils._last_check
    orig_last_mtime = rulesets_utils._last_mtime
    orig_version = rulesets_utils._version
    yield
    rulesets_utils._last_check = orig_last_check
    rulesets_utils._last_mtime = orig_last_mtime
    rulesets_utils._version = orig_version


class TestMaybeReloadRules:
    def test_noop_without_rulesets(self):
        """Config with no rulesets should be skipped entirely."""
        config = HttpProxyConfig()
        assert config.rulesets == ()
        maybe_reload_rules(config)
        # No crash, no _rv set
        assert not hasattr(config, "_rv")

    def test_skips_when_interval_not_elapsed(self):
        """Should not stat the file if the interval hasn't elapsed."""
        config = HttpProxyConfig(rulesets=["pypi"])
        rulesets_utils._last_check = time.monotonic()  # just checked
        rulesets_utils._version = 1
        object.__setattr__(config, "_rv", 1)  # already up to date

        with patch("pathlib.Path.stat") as mock_stat:
            maybe_reload_rules(config)
            mock_stat.assert_not_called()

    def test_reloads_when_mtime_changes(self):
        """Should reload the module and bump version when mtime changes."""
        config = HttpProxyConfig(rulesets=["pypi"])
        original_rules = config.rules

        # Force the interval check to trigger
        rulesets_utils._last_check = 0.0
        rulesets_utils._last_mtime = 0.0  # different from real mtime
        old_version = rulesets_utils._version

        maybe_reload_rules(config)

        # Version should have bumped (real mtime != 0.0)
        assert rulesets_utils._version == old_version + 1
        # Config should have _rv set
        assert config._rv == rulesets_utils._version
        # Rules should still be valid (module reloaded with same content)
        assert len(config.rules) == len(original_rules)

    def test_no_reload_when_mtime_unchanged(self):
        """Should not reload if mtime matches."""
        config = HttpProxyConfig(rulesets=["pypi"])

        # Set _last_mtime to the actual file mtime
        real_mtime = rulesets_utils._rulesets_path.stat().st_mtime
        rulesets_utils._last_check = 0.0
        rulesets_utils._last_mtime = real_mtime
        old_version = rulesets_utils._version

        maybe_reload_rules(config)

        # Version should NOT have bumped
        assert rulesets_utils._version == old_version

    def test_config_rules_updated_after_version_bump(self):
        """Config with stale _rv should get rules re-resolved."""
        config = HttpProxyConfig(rulesets=["pypi"])
        original_rules = config.rules

        # Simulate a version bump happened (from another config triggering reload)
        rulesets_utils._version = 42
        rulesets_utils._last_check = time.monotonic()  # recent check

        maybe_reload_rules(config)

        assert config._rv == 42
        # Rules re-resolved (same content, same result)
        assert len(config.rules) == len(original_rules)

    def test_oserror_handled_gracefully(self):
        """Should not crash if rulesets.py is temporarily missing."""
        config = HttpProxyConfig(rulesets=["pypi"])
        rulesets_utils._last_check = 0.0

        with patch(
            "pathlib.Path.stat",
            side_effect=OSError("file not found"),
        ):
            # Should not raise
            maybe_reload_rules(config)

    def test_multiple_configs_all_updated(self):
        """Multiple HttpProxyConfig objects should all get updated."""
        config_a = HttpProxyConfig(rulesets=["pypi"])
        config_b = HttpProxyConfig(rulesets=["pypi", "github"])

        # Simulate a version bump
        rulesets_utils._version = 99
        rulesets_utils._last_check = time.monotonic()

        maybe_reload_rules(config_a)
        maybe_reload_rules(config_b)

        assert config_a._rv == 99
        assert config_b._rv == 99
        assert len(config_a.rules) == 2  # pypi only
        assert len(config_b.rules) == 4  # pypi + github
