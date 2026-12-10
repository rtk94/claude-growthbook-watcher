"""The command line."""

import json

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
