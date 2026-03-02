"""Tests for the cron integration: parsing, scheduling, and session dispatch."""

from __future__ import annotations

import textwrap
from datetime import UTC, datetime
from pathlib import Path

import pytest

from foreman.integrations.cron import (
    CronJob,
    Integration,
    _parse_frontmatter,
    load_cron_dir,
    load_cron_file,
    parse_cron_expr,
)

# ---------------------------------------------------------------------------
# parse_cron_expr
# ---------------------------------------------------------------------------


class TestParseCronExpr:
    def test_every_minute(self):
        minute, hour, dom, month, dow = parse_cron_expr("* * * * *")
        assert minute == set(range(60))
        assert hour == set(range(24))
        assert dom == set(range(1, 32))
        assert month == set(range(1, 13))
        assert dow == set(range(7))

    def test_specific_values(self):
        minute, hour, dom, month, dow = parse_cron_expr("30 9 15 6 1")
        assert minute == {30}
        assert hour == {9}
        assert dom == {15}
        assert month == {6}
        # cron 1 = Monday -> Python 0 (Monday)
        assert dow == {0}

    def test_step(self):
        minute, *_ = parse_cron_expr("*/15 * * * *")
        assert minute == {0, 15, 30, 45}

    def test_range(self):
        _, hour, *_ = parse_cron_expr("0 9-17 * * *")
        assert hour == set(range(9, 18))

    def test_range_with_step(self):
        _, hour, *_ = parse_cron_expr("0 0-23/2 * * *")
        assert hour == {0, 2, 4, 6, 8, 10, 12, 14, 16, 18, 20, 22}

    def test_comma_separated(self):
        minute, *_ = parse_cron_expr("0,15,30,45 * * * *")
        assert minute == {0, 15, 30, 45}

    def test_dow_sunday_zero(self):
        """Cron 0 = Sunday -> Python 6."""
        *_, dow = parse_cron_expr("* * * * 0")
        assert dow == {6}

    def test_dow_sunday_seven(self):
        """Cron 7 = Sunday -> Python 6."""
        *_, dow = parse_cron_expr("* * * * 7")
        assert dow == {6}

    def test_dow_monday_through_friday(self):
        """Cron 1-5 = Mon-Fri -> Python 0-4."""
        *_, dow = parse_cron_expr("* * * * 1-5")
        assert dow == {0, 1, 2, 3, 4}

    def test_wrong_field_count_raises(self):
        with pytest.raises(ValueError, match="5 fields"):
            parse_cron_expr("* * *")

    def test_too_many_fields_raises(self):
        with pytest.raises(ValueError, match="5 fields"):
            parse_cron_expr("* * * * * *")

    def test_daily_at_nine(self):
        minute, hour, dom, month, dow = parse_cron_expr("0 9 * * *")
        assert minute == {0}
        assert hour == {9}
        assert dom == set(range(1, 32))
        assert month == set(range(1, 13))
        assert dow == set(range(7))


# ---------------------------------------------------------------------------
# CronJob.matches
# ---------------------------------------------------------------------------


class TestCronJobMatches:
    def _job(self, cron: str) -> CronJob:
        return CronJob(
            name="test",
            description="",
            cron=cron,
            profile="test",
            timeout=60,
            enabled=True,
            prompt="do stuff",
            source_path=Path("/dev/null"),
        )

    def test_every_minute_matches(self):
        job = self._job("* * * * *")
        dt = datetime(2026, 2, 18, 14, 30, tzinfo=UTC)
        assert job.matches(dt)

    def test_specific_time_matches(self):
        job = self._job("30 9 * * *")
        # 2026-02-18 09:30 UTC is a Wednesday
        dt = datetime(2026, 2, 18, 9, 30, tzinfo=UTC)
        assert job.matches(dt)

    def test_specific_time_no_match(self):
        job = self._job("30 9 * * *")
        dt = datetime(2026, 2, 18, 10, 30, tzinfo=UTC)
        assert not job.matches(dt)

    def test_dow_filter(self):
        # cron 3 = Wednesday -> Python 2 (Wednesday)
        job = self._job("0 9 * * 3")
        # 2026-02-18 is a Wednesday
        wednesday = datetime(2026, 2, 18, 9, 0, tzinfo=UTC)
        thursday = datetime(2026, 2, 19, 9, 0, tzinfo=UTC)
        assert wednesday.weekday() == 2  # Wednesday
        assert job.matches(wednesday)
        assert not job.matches(thursday)

    def test_month_filter(self):
        job = self._job("0 0 1 6 *")
        june = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
        july = datetime(2026, 7, 1, 0, 0, tzinfo=UTC)
        assert job.matches(june)
        assert not job.matches(july)


# ---------------------------------------------------------------------------
# Frontmatter parsing
# ---------------------------------------------------------------------------


class TestParseFrontmatter:
    def test_basic(self):
        text = textwrap.dedent("""\
            ---
            name: my-job
            cron: 0 9 * * *
            profile: red
            ---

            This is the prompt.
        """)
        kvs, body = _parse_frontmatter(text)
        assert kvs["name"] == "my-job"
        assert kvs["cron"] == "0 9 * * *"
        assert kvs["profile"] == "red"
        assert "This is the prompt." in body

    def test_missing_frontmatter(self):
        with pytest.raises(ValueError, match="Missing frontmatter"):
            _parse_frontmatter("no frontmatter here")

    def test_empty_body(self):
        text = "---\nname: x\n---\n"
        kvs, body = _parse_frontmatter(text)
        assert kvs["name"] == "x"
        assert body.strip() == ""


# ---------------------------------------------------------------------------
# load_cron_file
# ---------------------------------------------------------------------------


class TestLoadCronFile:
    def test_valid_file(self, tmp_path):
        p = tmp_path / "job.md"
        p.write_text(
            textwrap.dedent("""\
            ---
            name: test-job
            description: A test job
            cron: 0 9 * * *
            profile: red
            timeout: 300
            enabled: true
            ---

            Run the tests and report.
        """)
        )
        job = load_cron_file(p)
        assert job.name == "test-job"
        assert job.description == "A test job"
        assert job.cron == "0 9 * * *"
        assert job.profile == "red"
        assert job.timeout == 300
        assert job.enabled is True
        assert "Run the tests" in job.prompt
        assert job.source_path == p

    def test_defaults(self, tmp_path):
        p = tmp_path / "job.md"
        p.write_text(
            textwrap.dedent("""\
            ---
            name: minimal
            cron: */5 * * * *
            profile: red
            timeout: 600
            ---

            Do something.
        """)
        )
        job = load_cron_file(p)
        assert job.timeout == 600
        assert job.enabled is True
        assert job.description == ""

    def test_disabled(self, tmp_path):
        p = tmp_path / "job.md"
        p.write_text(
            textwrap.dedent("""\
            ---
            name: off
            cron: 0 0 * * *
            profile: red
            timeout: 600
            enabled: false
            ---

            Disabled job.
        """)
        )
        job = load_cron_file(p)
        assert job.enabled is False

    def test_missing_name(self, tmp_path):
        p = tmp_path / "bad.md"
        p.write_text(
            textwrap.dedent("""\
            ---
            cron: 0 0 * * *
            profile: red
            ---

            No name.
        """)
        )
        with pytest.raises(ValueError, match="missing 'name'"):
            load_cron_file(p)

    def test_missing_cron(self, tmp_path):
        p = tmp_path / "bad.md"
        p.write_text(
            textwrap.dedent("""\
            ---
            name: x
            profile: red
            ---

            No cron.
        """)
        )
        with pytest.raises(ValueError, match="missing 'cron'"):
            load_cron_file(p)

    def test_missing_profile(self, tmp_path):
        p = tmp_path / "bad.md"
        p.write_text(
            textwrap.dedent("""\
            ---
            name: x
            cron: 0 0 * * *
            ---

            No profile.
        """)
        )
        with pytest.raises(ValueError, match="missing 'profile'"):
            load_cron_file(p)

    def test_empty_prompt(self, tmp_path):
        p = tmp_path / "bad.md"
        p.write_text(
            textwrap.dedent("""\
            ---
            name: x
            cron: 0 0 * * *
            profile: red
            timeout: 600
            ---
        """)
        )
        with pytest.raises(ValueError, match="empty prompt"):
            load_cron_file(p)

    def test_invalid_cron_expr(self, tmp_path):
        p = tmp_path / "bad.md"
        p.write_text(
            textwrap.dedent("""\
            ---
            name: x
            cron: not a cron
            profile: red
            timeout: 600
            ---

            Some prompt.
        """)
        )
        with pytest.raises(ValueError):
            load_cron_file(p)


# ---------------------------------------------------------------------------
# load_cron_dir
# ---------------------------------------------------------------------------


class TestLoadCronDir:
    def test_loads_md_files(self, tmp_path):
        (tmp_path / "job1.md").write_text(
            textwrap.dedent("""\
            ---
            name: job1
            cron: 0 9 * * *
            profile: red
            timeout: 600
            ---

            Prompt 1.
        """)
        )
        (tmp_path / "job2.md").write_text(
            textwrap.dedent("""\
            ---
            name: job2
            cron: 0 18 * * *
            profile: green
            timeout: 600
            ---

            Prompt 2.
        """)
        )
        jobs = load_cron_dir(tmp_path)
        names = [j.name for j in jobs]
        assert "job1" in names
        assert "job2" in names

    def test_skips_readme(self, tmp_path):
        (tmp_path / "README.md").write_text("# Crons\n\nIgnore me.")
        (tmp_path / "real.md").write_text(
            textwrap.dedent("""\
            ---
            name: real
            cron: 0 0 * * *
            profile: red
            timeout: 600
            ---

            Real prompt.
        """)
        )
        jobs = load_cron_dir(tmp_path)
        assert len(jobs) == 1
        assert jobs[0].name == "real"

    def test_skips_bad_files(self, tmp_path):
        (tmp_path / "bad.md").write_text("no frontmatter")
        (tmp_path / "good.md").write_text(
            textwrap.dedent("""\
            ---
            name: good
            cron: 0 0 * * *
            profile: red
            timeout: 600
            ---

            Good prompt.
        """)
        )
        jobs = load_cron_dir(tmp_path)
        assert len(jobs) == 1
        assert jobs[0].name == "good"

    def test_nonexistent_dir(self, tmp_path):
        jobs = load_cron_dir(tmp_path / "nope")
        assert jobs == []

    def test_ignores_non_md(self, tmp_path):
        (tmp_path / "notes.txt").write_text("not a cron job")
        jobs = load_cron_dir(tmp_path)
        assert jobs == []

    def test_duplicate_names_skipped(self, tmp_path):
        (tmp_path / "a.md").write_text(
            textwrap.dedent("""\
            ---
            name: dupe
            cron: 0 0 * * *
            profile: red
            timeout: 600
            ---

            First.
        """)
        )
        (tmp_path / "b.md").write_text(
            textwrap.dedent("""\
            ---
            name: dupe
            cron: 0 12 * * *
            profile: red
            timeout: 600
            ---

            Second.
        """)
        )
        jobs = load_cron_dir(tmp_path)
        assert len(jobs) == 1
        assert jobs[0].name == "dupe"


# ---------------------------------------------------------------------------
# Integration protocol methods
# ---------------------------------------------------------------------------


class TestIntegrationProtocol:
    """Test the Integration class methods that don't require running sessions."""

    def _make_integration(self, tmp_path):
        from foreman.config import Config, IntegrationEntry, ProfileConfig, ServerConfig
        from foreman.session import SessionManager

        profile = ProfileConfig(template="test-template", name="test")
        config = Config(
            profiles={"test": profile},
            integrations=[
                IntegrationEntry(
                    type="cron",
                    profile="test",
                    settings={"cron_dir": str(tmp_path)},
                )
            ],
            server=ServerConfig(),
        )
        sm = SessionManager()
        return Integration(
            config=config,
            profiles=config.profiles,
            session_manager=sm,
            cron_dir=tmp_path,
        )

    def test_agent_prompt_vars(self, tmp_path):
        integ = self._make_integration(tmp_path)
        from foreman.audit import SessionLog
        from foreman.session import Session

        session = Session(
            name="test-cron-1",
            key=("cron", "test-job"),
            reply_handle={
                "job_name": "test-job",
                "cron": "0 9 * * *",
                "trigger_time": "2026-02-18T09:00:00+00:00",
                "prompt": "Do stuff.",
                "timeout": 60,
            },
            integration=integ,
            profile=next(iter(integ.profiles.values())),
            audit_log=SessionLog("test-cron-1", tmp_path),
        )
        vars_ = integ.agent_prompt_vars(session)
        assert "integration_prompt" in vars_
        assert "test-job" in vars_["integration_prompt"]
        assert "0 9 * * *" in vars_["integration_prompt"]
        assert "scheduled cron job" in vars_["integration_prompt"]

    def test_fetch_context(self, tmp_path):
        integ = self._make_integration(tmp_path)
        from foreman.audit import SessionLog
        from foreman.session import Session

        session = Session(
            name="test-cron-2",
            key=("cron", "test-job"),
            reply_handle={
                "job_name": "test-job",
                "description": "",
                "trigger_time": "2026-02-18T09:00:00+00:00",
                "prompt": "Run the report.",
                "timeout": 60,
            },
            integration=integ,
            profile=next(iter(integ.profiles.values())),
            audit_log=SessionLog("test-cron-2", tmp_path),
        )
        msgs, token = integ.fetch_context(session)
        assert msgs == []
        assert token == "2026-02-18T09:00:00+00:00"

    def test_from_entry(self, tmp_path):
        from foreman.config import Config, ProfileConfig, ServerConfig
        from foreman.session import SessionManager

        profile = ProfileConfig(template="test-template", name="test")
        config = Config(
            profiles={"test": profile},
            integrations=[],
            server=ServerConfig(),
        )
        sm = SessionManager()
        settings = {"cron_dir": str(tmp_path)}
        integ = Integration.from_entry(config, settings, profile, sm)
        assert integ.cron_dir == tmp_path
        assert integ.profiles == config.profiles

    def test_on_agent_idle_triggers_shutdown(self, tmp_path):
        integ = self._make_integration(tmp_path)
        from foreman.audit import SessionLog
        from foreman.session import Session

        session = Session(
            name="test-cron-idle",
            key=("cron", "test-job"),
            reply_handle={
                "job_name": "test-job",
                "description": "",
                "trigger_time": "2026-02-18T09:00:00+00:00",
                "cron": "0 9 * * *",
                "prompt": "Do stuff.",
                "timeout": 60,
            },
            integration=integ,
            profile=next(iter(integ.profiles.values())),
            audit_log=SessionLog("test-cron-idle", tmp_path),
        )
        assert not session.shutdown.is_set()
        integ.on_agent_idle(session)
        assert session.shutdown.is_set()

    def test_from_entry_missing_cron_dir(self, tmp_path):
        from foreman.config import Config, ProfileConfig, ServerConfig
        from foreman.session import SessionManager

        profile = ProfileConfig(template="test-template", name="test")
        config = Config(
            profiles={"test": profile},
            integrations=[],
            server=ServerConfig(),
        )
        sm = SessionManager()
        with pytest.raises(KeyError, match="cron_dir"):
            Integration.from_entry(config, {}, profile, sm)
