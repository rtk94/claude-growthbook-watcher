"""The command line."""

import json
from importlib.metadata import version

import pytest

from claude_growthbook_watcher.cli import main
from claude_growthbook_watcher.diff import Change
from claude_growthbook_watcher.store import Store


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "cachedGrowthBookFeatures": {"tengu_a": False},
                "cachedFeatureFlags": {"tengu_a": False},
                "cachedGrowthBookFeaturesAt": 1796876718321,
            }
        )
    )
    (home / ".claude" / "settings.json").write_text(json.dumps({"model": "claude-opus-4-8"}))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CGW_DB", str(tmp_path / "cgw.db"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return home


def test_watch_once_records_a_baseline(home, tmp_path, capsys):
    assert main(["watch", "--once"]) == 0
    with Store(tmp_path / "cgw.db") as store:
        assert store.load_state("flags")["flags.tengu_a"] is False
    assert "baseline" in capsys.readouterr().out.lower()


def test_watch_once_reports_the_changes_it_wrote(home, tmp_path, capsys):
    main(["watch", "--once"])
    (home / ".claude" / "settings.json").write_text(json.dumps({"model": "claude-opus-5"}))
    assert main(["watch", "--once"]) == 0
    out = capsys.readouterr().out
    assert "model" in out
    assert "claude-opus-5" in out


def test_no_changes_says_so(home, capsys):
    main(["watch", "--once"])
    assert main(["watch", "--once"]) == 0
    assert "no changes" in capsys.readouterr().out.lower()


def test_the_db_flag_overrides_the_environment(home, tmp_path):
    other = tmp_path / "elsewhere" / "other.db"
    assert main(["watch", "--once", "--db", str(other)]) == 0
    assert other.exists()
    assert not (tmp_path / "cgw.db").exists()


def test_options_work_before_the_subcommand_too(home, tmp_path):
    """`cgw --db X watch` must not silently write to the default database."""
    other = tmp_path / "before" / "other.db"
    assert main(["--db", str(other), "watch", "--once"]) == 0
    assert other.exists()
    assert not (tmp_path / "cgw.db").exists()


def test_a_subcommand_option_overrides_the_one_before_it(home, tmp_path):
    chosen = tmp_path / "chosen.db"
    assert main(["--db", str(tmp_path / "ignored.db"), "watch", "--once", "--db", str(chosen)]) == 0
    assert chosen.exists()
    assert not (tmp_path / "ignored.db").exists()


def test_only_the_events_of_this_run_are_printed(home, tmp_path, capsys):
    """The installed service may be writing to the same database."""
    main(["watch", "--once"])
    with Store(tmp_path / "cgw.db") as store:
        store.commit(
            "flags",
            store.load_state("flags"),
            [Change(key="flags.someone_else", old=False, new=True, kind="changed")],
            ts="2099-01-01T00:00:00+00:00",
        )
    capsys.readouterr()
    (home / ".claude" / "settings.json").write_text(json.dumps({"model": "claude-opus-5"}))
    main(["watch", "--once"])
    out = capsys.readouterr().out
    assert "model" in out
    assert "someone_else" not in out


def test_no_subcommand_is_an_error_with_usage(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main([])
    assert exit_info.value.code == 2
    assert "usage" in capsys.readouterr().err.lower()


def test_version_prints_the_installed_version_without_a_subcommand(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"cgw {version('claude-growthbook-watcher')}"


def test_an_unreadable_source_is_not_a_crash(tmp_path, monkeypatch, capsys):
    home = tmp_path / "empty-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CGW_DB", str(tmp_path / "cgw.db"))
    assert main(["watch", "--once"]) == 0
    out = capsys.readouterr().out
    # Nothing was stored, so claiming a baseline of 0 keys would be a lie.
    assert "baseline" not in out
    assert "no changes" in out.lower()


class TestReport:
    def test_reports_the_changes_it_recorded(self, home, tmp_path, capsys):
        main(["watch", "--once"])
        (home / ".claude" / "settings.json").write_text(json.dumps({"model": "claude-opus-5"}))
        main(["watch", "--once"])
        capsys.readouterr()
        assert main(["report"]) == 0
        out = capsys.readouterr().out
        assert "model" in out
        assert "claude-opus-5" in out
        assert "1 change, 1 key" in out

    def test_an_empty_log_says_so(self, home, capsys):
        main(["watch", "--once"])
        capsys.readouterr()
        main(["report"])
        assert "no changes recorded" in capsys.readouterr().out

    def test_filters_by_key_pattern(self, home, tmp_path, capsys):
        main(["watch", "--once"])
        (home / ".claude" / "settings.json").write_text(json.dumps({"model": "claude-opus-5"}))
        main(["watch", "--once"])
        capsys.readouterr()
        main(["report", "--key", "flags.*"])
        assert "no changes recorded" in capsys.readouterr().out
        main(["report", "--key", "model"])
        assert "claude-opus-5" in capsys.readouterr().out

    def _with_an_old_event(self, home, tmp_path):
        """One recent change plus one from last year, so a filter has something to exclude."""
        main(["watch", "--once"])
        (home / ".claude" / "settings.json").write_text(json.dumps({"model": "claude-opus-5"}))
        main(["watch", "--once"])
        with Store(tmp_path / "cgw.db") as store:
            store.commit(
                "flags",
                store.load_state("flags"),
                [Change(key="flags.ancient", old=False, new=True, kind="changed")],
                ts="2025-01-01T00:00:00+00:00",
            )

    def test_filters_by_time(self, home, tmp_path, capsys):
        self._with_an_old_event(home, tmp_path)
        capsys.readouterr()
        main(["report"])
        both = capsys.readouterr().out
        assert "flags.ancient" in both and "model" in both

        main(["report", "--since", "1h"])
        recent = capsys.readouterr().out
        assert "model" in recent
        assert "flags.ancient" not in recent  # the filter must actually exclude something

    def test_filters_by_source(self, home, tmp_path, capsys):
        self._with_an_old_event(home, tmp_path)
        capsys.readouterr()
        main(["report", "--source", "settings"])
        out = capsys.readouterr().out
        assert "model" in out
        assert "flags.ancient" not in out

    def test_limit_keeps_the_newest(self, home, tmp_path, capsys):
        self._with_an_old_event(home, tmp_path)
        capsys.readouterr()
        main(["report", "--limit", "1"])
        out = capsys.readouterr().out
        assert "model" in out
        assert "flags.ancient" not in out
        assert "1 change, 1 key" in out

    def test_a_negative_limit_is_rejected_with_usage(self, home, capsys):
        main(["watch", "--once"])
        with pytest.raises(SystemExit) as exit_info:
            main(["report", "--limit", "-1"])
        assert exit_info.value.code == 2
        assert "negative" in capsys.readouterr().err

    def test_a_bad_since_is_a_clear_error_not_a_traceback(self, home, capsys):
        main(["watch", "--once"])
        assert main(["report", "--since", "soon"]) == 2
        assert "cannot read 'soon'" in capsys.readouterr().err

    def test_a_missing_database_is_a_clear_error(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("CGW_DB", str(tmp_path / "absent.db"))
        assert main(["report"]) == 1
        assert "no database" in capsys.readouterr().err.lower()

    def test_a_file_that_is_not_a_database_is_a_clear_error(self, tmp_path, monkeypatch, capsys):
        not_a_db = tmp_path / "junk.db"
        not_a_db.write_text("I am not a database\n" * 100)
        monkeypatch.setenv("CGW_DB", str(not_a_db))
        assert main(["report"]) == 1
        assert "cannot read" in capsys.readouterr().err

    def test_a_newer_schema_is_a_clear_error(self, home, tmp_path, monkeypatch, capsys):
        main(["watch", "--once"])
        with Store(tmp_path / "cgw.db") as store:
            store._conn.execute(  # noqa: SLF001 - simulating a database from a future build
                "UPDATE meta SET value = '99' WHERE key = 'schema_version'"
            )
        capsys.readouterr()
        assert main(["report"]) == 1
        assert "cannot read" in capsys.readouterr().err

    def test_reporting_never_creates_a_database(self, tmp_path, monkeypatch):
        absent = tmp_path / "absent.db"
        monkeypatch.setenv("CGW_DB", str(absent))
        main(["report"])
        assert not absent.exists()


class TestInstallUnit:
    def test_writes_the_unit_and_prints_the_enable_command(self, home, tmp_path, capsys):
        assert main(["install-unit"]) == 0
        out = capsys.readouterr().out
        unit = tmp_path / "home" / ".config" / "systemd" / "user" / "cgw.service"
        assert unit.exists()
        assert str(unit) in out
        assert "systemctl --user enable --now cgw" in out

    def test_it_does_not_enable_anything_itself(self, home, monkeypatch):
        def fail(*args, **kwargs):
            raise AssertionError("install-unit must not touch systemctl")

        monkeypatch.setattr("subprocess.run", fail)
        assert main(["install-unit"]) == 0

    def test_an_edited_unit_is_not_clobbered(self, home, tmp_path, capsys):
        main(["install-unit"])
        unit = tmp_path / "home" / ".config" / "systemd" / "user" / "cgw.service"
        unit.write_text("# mine\n")
        assert main(["install-unit"]) == 1
        assert unit.read_text() == "# mine\n"
        assert "--force" in capsys.readouterr().err

    def test_force_replaces_it(self, home, tmp_path):
        main(["install-unit"])
        unit = tmp_path / "home" / ".config" / "systemd" / "user" / "cgw.service"
        unit.write_text("# mine\n")
        assert main(["install-unit", "--force"]) == 0
        assert "ExecStart=" in unit.read_text()

    def test_the_unit_records_the_database_path_in_use(self, home, tmp_path):
        main(["install-unit", "--db", str(tmp_path / "chosen.db")])
        unit = tmp_path / "home" / ".config" / "systemd" / "user" / "cgw.service"
        assert f"--db {tmp_path / 'chosen.db'} watch" in unit.read_text()

    def test_the_unit_records_the_database_from_the_environment(self, home, tmp_path):
        """$CGW_DB is the documented override; a unit without it would write elsewhere than
        `cgw report` reads, and the timeline would stay empty forever."""
        main(["install-unit"])
        unit = tmp_path / "home" / ".config" / "systemd" / "user" / "cgw.service"
        assert f"--db {tmp_path / 'cgw.db'} watch" in unit.read_text()
