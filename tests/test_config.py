"""Tests for Python configuration parsing."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from foreman.config import _build_config, load_config


def _write_config(tmp_path: Path, source: str) -> Path:
    p = tmp_path / "foreman.py"
    p.write_text(textwrap.dedent(source))
    return p


class TestLoadConfig:
    def test_minimal_cron(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {"template": "foreman-template"},
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        assert len(cfg.integrations) == 1
        assert cfg.integrations[0].type == "cron"
        assert cfg.integrations[0].settings["cron_dir"] == "/etc/foreman/crons"
        assert cfg.integrations[0].profile == "sandbox"
        assert "sandbox" in cfg.profiles
        assert cfg.profiles["sandbox"].template == "foreman-template"
        assert cfg.profiles["sandbox"].internet is False

    def test_minimal_sandboxed(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {"template": "foreman-template"},
                }
                integrations = [
                    {
                        "type": "sandboxed",
                        "profile": "sandbox",
                        "container": "my-signal-bot",
                        "phone_number": "+1234567890",
                    },
                ]
                """,
            )
        )
        assert len(cfg.integrations) == 1
        assert cfg.integrations[0].type == "sandboxed"
        assert cfg.integrations[0].settings["container"] == "my-signal-bot"

    def test_multiple_integrations_same_type(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {"template": "foreman-template"},
                }
                integrations = [
                    {
                        "type": "sandboxed",
                        "profile": "sandbox",
                        "container": "bot1",
                    },
                    {
                        "type": "sandboxed",
                        "profile": "sandbox",
                        "container": "bot2",
                    },
                ]
                """,
            )
        )
        assert len(cfg.integrations) == 2
        assert cfg.integrations[0].settings["container"] == "bot1"
        assert cfg.integrations[1].settings["container"] == "bot2"

    def test_multiple_profiles(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {
                        "template": "foreman-template",
                        "internet": False,
                    },
                    "open": {
                        "template": "foreman-template-open",
                        "internet": True,
                    },
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "open",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        assert len(cfg.profiles) == 2
        assert cfg.profiles["sandbox"].internet is False
        assert cfg.profiles["open"].internet is True
        assert cfg.profiles["open"].template == "foreman-template-open"

    def test_server_config(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                server = {"port": 9090}
                profiles = {
                    "sandbox": {"template": "foreman-template"},
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        assert cfg.server.port == 9090

    def test_server_defaults(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {"template": "foreman-template"},
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        assert cfg.server.port == 8080

    def test_mount_single(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {
                        "template": "foreman-template",
                        "mount": [
                            {
                                "source": "/data/logs",
                                "dest": "/home/user/logs",
                                "read_only": True,
                                "prompt": "Logs are at ~/logs.",
                            },
                        ],
                    },
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        mounts = cfg.profiles["sandbox"].mounts
        assert len(mounts) == 1
        assert mounts[0].source == "/data/logs"
        assert mounts[0].dest == "/home/user/logs"
        assert mounts[0].read_only is True
        assert mounts[0].prompt == "Logs are at ~/logs."

    def test_mount_multiple(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {
                        "template": "foreman-template",
                        "mount": [
                            {
                                "source": "/data/logs",
                                "dest": "/home/user/logs",
                                "prompt": "Logs here.",
                                "read_only": True,
                            },
                            {
                                "source": "/data/workspace",
                                "dest": "/workspace",
                                "prompt": "Workspace here.",
                                "read_only": False,
                            },
                        ],
                    },
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        mounts = cfg.profiles["sandbox"].mounts
        assert len(mounts) == 2
        assert mounts[0].source == "/data/logs"
        assert mounts[1].source == "/data/workspace"
        assert mounts[1].read_only is False

    def test_data_root_custom(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                logging = {"data_root": "/var/lib/foreman"}
                profiles = {
                    "sandbox": {"template": "foreman-template"},
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        assert cfg.data_root == Path("/var/lib/foreman")
        assert cfg.log_root == Path("/var/lib/foreman/logs")

    def test_data_root_default(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {"template": "foreman-template"},
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        assert cfg.data_root == Path("~/.local/share/foreman").expanduser()
        assert cfg.log_root == Path("~/.local/share/foreman/logs").expanduser()

    def test_mounts_default_empty(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {"template": "foreman-template"},
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        assert cfg.profiles["sandbox"].mounts == ()

    def test_profile_with_capabilities(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {
                        "template": "foreman-template",
                        "capabilities": {
                            "anthropic": {
                                "type": "anthropic",
                                "api_key": "sk-ant-xxx",
                            },
                            "openai": {
                                "type": "openai",
                                "api_key": "sk-xxx",
                                "upstream_url": "https://api.openai.com",
                            },
                        },
                    },
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        caps = cfg.profiles["sandbox"].capabilities
        assert "anthropic" in caps
        assert caps["anthropic"]["type"] == "anthropic"
        assert caps["anthropic"]["api_key"] == "sk-ant-xxx"
        assert "openai" in caps
        assert caps["openai"]["upstream_url"] == "https://api.openai.com"

    def test_profile_without_capabilities(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {"template": "foreman-template"},
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        assert cfg.profiles["sandbox"].capabilities == {}

    def test_capability_missing_type_rejected(self, tmp_path):
        with pytest.raises(KeyError, match="Missing 'type'"):
            load_config(
                _write_config(
                    tmp_path,
                    """\
                    profiles = {
                        "sandbox": {
                            "template": "foreman-template",
                            "capabilities": {
                                "openai": {"upstream_url": "https://api.openai.com"},
                            },
                        },
                    }
                    integrations = [
                        {
                            "type": "cron",
                            "profile": "sandbox",
                            "cron_dir": "/etc/foreman/crons",
                        },
                    ]
                    """,
                )
            )

    def test_incus_timeout(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                incus = {"timeout": 120}
                profiles = {
                    "sandbox": {"template": "foreman-template"},
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        assert cfg.incus.timeout == 120

    def test_integration_custom_settings(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {"template": "foreman-template"},
                }
                integrations = [
                    {
                        "type": "sandboxed",
                        "profile": "sandbox",
                        "container": "my-bot",
                        "poll_interval": 60,
                    },
                ]
                """,
            )
        )
        assert cfg.integrations[0].settings["poll_interval"] == 60

    def test_profile_with_http_proxy(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {
                        "template": "foreman-template",
                        "rulesets": ["pypi"],
                    },
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        hp = cfg.profiles["sandbox"].http_proxy
        assert hp.rulesets == ("pypi",)
        assert len(hp.rules) == 2
        assert hp.rules[0].domain_glob == "pypi.org"
        assert hp.rules[1].domain_glob == "files.pythonhosted.org"

    def test_http_proxy_rulesets_all(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {
                        "template": "foreman-template",
                        "rulesets": "all",
                    },
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        hp = cfg.profiles["sandbox"].http_proxy
        domains = [r.domain_glob for r in hp.rules]
        assert "pypi.org" in domains
        assert "github.com" in domains
        assert "deb.debian.org" in domains
        assert "registry-1.docker.io" in domains

    def test_http_proxy_multiple_rulesets(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {
                        "template": "foreman-template",
                        "rulesets": ["pypi", "github"],
                    },
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        hp = cfg.profiles["sandbox"].http_proxy
        domains = [r.domain_glob for r in hp.rules]
        assert "pypi.org" in domains
        assert "github.com" in domains
        assert "deb.debian.org" not in domains

    def test_http_proxy_rulesets_all_as_list(self, tmp_path):
        """'rulesets': ['all'] also works (list form)."""
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {
                        "template": "foreman-template",
                        "rulesets": ["all"],
                    },
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        hp = cfg.profiles["sandbox"].http_proxy
        domains = [r.domain_glob for r in hp.rules]
        assert "pypi.org" in domains
        assert "github.com" in domains

    def test_http_proxy_unknown_ruleset_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="Unknown http_proxy ruleset"):
            load_config(
                _write_config(
                    tmp_path,
                    """\
                    profiles = {
                        "sandbox": {
                            "template": "foreman-template",
                            "rulesets": ["nonexistent"],
                        },
                    }
                    integrations = [
                        {
                            "type": "cron",
                            "profile": "sandbox",
                            "cron_dir": "/etc/foreman/crons",
                        },
                    ]
                    """,
                )
            )

    def test_profile_without_rulesets(self, tmp_path):
        """Profile with no rulesets still has http_proxy (always-on), but no rules."""
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {"template": "foreman-template"},
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        hp = cfg.profiles["sandbox"].http_proxy
        assert len(hp.rules) == 0
        assert cfg.profiles["sandbox"].rulesets == ()

    def test_http_proxy_with_path_regex(self, tmp_path):
        """Built-in rulesets resolve with correct path_regex and methods."""
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {
                        "template": "foreman-template",
                        "rulesets": ["github"],
                    },
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        hp = cfg.profiles["sandbox"].http_proxy
        assert len(hp.rules) == 2
        assert all(r.domain_glob == "github.com" for r in hp.rules)
        # POST git-upload-pack rule
        post_rules = [r for r in hp.rules if r.methods == frozenset({"POST"})]
        assert len(post_rules) == 1
        assert "git-upload-pack" in post_rules[0].path_regex
        assert post_rules[0].path_regex_compiled is not None

    def test_profile_with_kvm(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {
                        "template": "foreman-template",
                        "kvm": True,
                    },
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        assert cfg.profiles["sandbox"].kvm is True

    def test_profile_without_kvm(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                profiles = {
                    "sandbox": {"template": "foreman-template"},
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        assert cfg.profiles["sandbox"].kvm is False

    def test_http_proxy_invalid_regex(self):
        with pytest.raises(ValueError, match="invalid path_regex"):
            # Directly construct an HttpProxyRule with invalid regex
            # (this can't happen via rulesets, but ensures HttpProxyRule
            # validation still works).
            from foreman.config import HttpProxyRule

            HttpProxyRule(domain_glob="example.com", path_regex="[invalid")


class TestConfigErrors:
    def test_missing_profile(self, tmp_path):
        with pytest.raises(KeyError, match=r"profile"):
            load_config(
                _write_config(
                    tmp_path,
                    """\
                    integrations = [
                        {
                            "type": "cron",
                            "profile": "sandbox",
                            "cron_dir": "/etc/foreman/crons",
                        },
                    ]
                    """,
                )
            )

    def test_invalid_profile_reference(self, tmp_path):
        with pytest.raises(ValueError, match=r"unknown profile 'nonexistent'"):
            load_config(
                _write_config(
                    tmp_path,
                    """\
                    profiles = {
                        "sandbox": {"template": "foreman-template"},
                    }
                    integrations = [
                        {
                            "type": "cron",
                            "profile": "nonexistent",
                            "cron_dir": "/etc/foreman/crons",
                        },
                    ]
                    """,
                )
            )

    def test_missing_integration_type(self, tmp_path):
        with pytest.raises(KeyError, match=r"type"):
            load_config(
                _write_config(
                    tmp_path,
                    """\
                    profiles = {
                        "sandbox": {"template": "foreman-template"},
                    }
                    integrations = [
                        {
                            "profile": "sandbox",
                            "user": "bot@example.com",
                        },
                    ]
                    """,
                )
            )

    def test_missing_template_in_profile(self, tmp_path):
        with pytest.raises(KeyError, match=r"template"):
            load_config(
                _write_config(
                    tmp_path,
                    """\
                    profiles = {
                        "sandbox": {"internet": False},
                    }
                    integrations = [
                        {
                            "type": "cron",
                            "profile": "sandbox",
                            "cron_dir": "/etc/foreman/crons",
                        },
                    ]
                    """,
                )
            )

    def test_invalid_integration_type(self, tmp_path):
        with pytest.raises(ValueError, match=r"identifier"):
            load_config(
                _write_config(
                    tmp_path,
                    """\
                    profiles = {
                        "sandbox": {"template": "foreman-template"},
                    }
                    integrations = [
                        {
                            "type": "my-hack",
                            "profile": "sandbox",
                            "webhook": "https://hooks.example.com/...",
                        },
                    ]
                    """,
                )
            )

    def test_file_not_found(self):
        with pytest.raises(FileNotFoundError):
            load_config(Path("/nonexistent/path.py"))

    def test_syntax_error_in_config(self, tmp_path):
        with pytest.raises(ValueError, match=r"Error executing config file"):
            load_config(
                _write_config(
                    tmp_path,
                    """\
                    profiles = {{{
                    """,
                )
            )

    def test_runtime_error_in_config(self, tmp_path):
        with pytest.raises(ValueError, match=r"Error executing config file"):
            load_config(
                _write_config(
                    tmp_path,
                    """\
                    1 / 0
                    """,
                )
            )

    def test_helper_variable_composition(self, tmp_path):
        cfg = load_config(
            _write_config(
                tmp_path,
                """\
                _base = {
                    "template": "foreman-template",
                    "internet": False,
                }
                profiles = {
                    "sandbox": {**_base},
                    "open": {**_base, "internet": True},
                }
                integrations = [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ]
                """,
            )
        )
        assert cfg.profiles["sandbox"].internet is False
        assert cfg.profiles["open"].internet is True
        assert cfg.profiles["sandbox"].template == "foreman-template"
        assert cfg.profiles["open"].template == "foreman-template"

    def test_build_config_from_dict(self):
        cfg = _build_config(
            {
                "profiles": {
                    "sandbox": {"template": "foreman-template"},
                },
                "integrations": [
                    {
                        "type": "cron",
                        "profile": "sandbox",
                        "cron_dir": "/etc/foreman/crons",
                    },
                ],
            }
        )
        assert "sandbox" in cfg.profiles
        assert cfg.profiles["sandbox"].template == "foreman-template"
        assert len(cfg.integrations) == 1
        assert cfg.integrations[0].type == "cron"

    def test_internet_true_with_rulesets_raises(self, tmp_path):
        with pytest.raises(ValueError, match=r"internet=True and rulesets"):
            load_config(
                _write_config(
                    tmp_path,
                    """\
                    profiles = {
                        "sandbox": {
                            "template": "foreman-template",
                            "internet": True,
                            "rulesets": ["pypi"],
                        },
                    }
                    integrations = []
                    """,
                )
            )
