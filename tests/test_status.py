"""`cgw status`: is the collector alive, and what has it caught lately."""

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from claude_growthbook_watcher.cli import main
from claude_growthbook_watcher.status import Status, ago, gather, is_active, render, render_line
from claude_growthbook_watcher.store import Store
from claude_growthbook_watcher.times import utc_iso

NOW = datetime(2026, 12, 11, 16, 0, tzinfo=UTC)


def _status(**kw) -> Status:
    base = {
        "alive_at": NOW - timedelta(seconds=30),
        "server_changes_24h": 12,
        "last_server_change": NOW - timedelta(hours=2),
        "unknown_7d": 0,
    }
    return Status(**(base | kw))


# --- ago -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (0, "0s"),
        (59, "59s"),
        (60, "1m"),
        (3599, "59m"),
        (3600, "1h"),
        (47 * 3600 + 3599, "47h"),
        (48 * 3600, "2d"),
        (-5, "0s"),  # clock skew must not print a negative age
    ],
)
def test_ago_picks_the_largest_whole_unit(seconds, text):
    assert ago(timedelta(seconds=seconds)) == text


# --- is_active -------------------------------------------------------------------------------


def test_active_within_the_grace_after_the_last_heartbeat():
    assert is_active(_status(alive_at=NOW - timedelta(seconds=120)), NOW)


def test_down_once_the_grace_has_passed():
    assert not is_active(_status(alive_at=NOW - timedelta(seconds=121)), NOW)


def test_never_ran_is_not_active():
    assert not is_active(_status(alive_at=None), NOW)


# --- render_line -----------------------------------------------------------------------------


def test_line_when_active_shows_changes_last_change_and_no_unknowns():
    assert render_line(_status(), NOW, color=False) == "cgw ● 12Δ/24h · last 2h"


def test_line_shows_unknown_attributions_only_when_there_are_some():
    assert render_line(_status(unknown_7d=3), NOW, color=False) == ("cgw ● 12Δ/24h · last 2h · 3?")


def test_line_without_any_server_change_says_none():
    line = render_line(_status(server_changes_24h=0, last_server_change=None), NOW, color=False)
    assert line == "cgw ● 0Δ/24h · last none"


def test_line_for_a_database_without_per_client_tables_shows_only_the_dot():
    line = render_line(_status(server_changes_24h=None, last_server_change=None), NOW, color=False)
    assert line == "cgw ●"


def test_line_when_down_says_how_long_and_hides_the_stats():
    line = render_line(_status(alive_at=NOW - timedelta(minutes=14)), NOW, color=False)
    assert line == "cgw ✗ down 14m"


def test_line_when_never_ran():
    assert render_line(_status(alive_at=None), NOW, color=False) == "cgw ✗ never ran"


def test_line_colours_the_dot_green_and_down_red():
    assert "\x1b[32m●\x1b[0m" in render_line(_status(), NOW, color=True)
    down = render_line(_status(alive_at=None), NOW, color=True)
    assert down.startswith("\x1b[31m") and down.endswith("\x1b[0m")


def test_line_colours_unknowns_yellow():
    assert "\x1b[33m3?\x1b[0m" in render_line(_status(unknown_7d=3), NOW, color=True)


def test_uncoloured_line_has_no_escapes():
    assert "\x1b" not in render_line(_status(unknown_7d=3), NOW, color=False)


# --- render (full) ---------------------------------------------------------------------------


def test_full_report_names_each_figure_in_words():
    text = "\n".join(render(_status(unknown_7d=3), NOW))
    assert "running" in text
    assert "12 flag changes from the server in the last 24 h" in text
    assert "2h ago" in text
    assert "3 changes with unknown cause in the last 7 days" in text


def test_full_report_when_down():
    text = "\n".join(render(_status(alive_at=NOW - timedelta(minutes=14)), NOW))
    assert "not running" in text
    assert "14m ago" in text


# --- gather (real database) ------------------------------------------------------------------


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "cgw.db"
    Store(path).close()  # creates and migrates the schema
    return path


def _exec(path, sql, params=()):
    conn = sqlite3.connect(path)
    with conn:
        conn.execute(sql, params)
    conn.close()


def _run(path, started, alive):
    _exec(
        path,
        "INSERT INTO collector_runs (started_at, alive_at) VALUES (?, ?)",
        (utc_iso(started), utc_iso(alive)),
    )


def _change(path, ts, key, status="server"):
    _exec(
        path,
        "INSERT INTO client_flag_changes (ts, kind, version, prev_ts, key, old_json, new_json,"
        " status) VALUES (?, 'cli', '2.1.341', ?, ?, 'false', 'true', ?)",
        (utc_iso(ts), utc_iso(ts - timedelta(hours=1)), key, status),
    )


def _event(path, ts, attribution, source="settings"):
    _exec(
        path,
        "INSERT INTO events (ts, source, key, old_json, new_json, attribution)"
        " VALUES (?, ?, 'model', '\"a\"', '\"b\"', ?)",
        (utc_iso(ts), source, attribution),
    )


def _gather(path):
    with Store(path, read_only=True) as store:
        return gather(store, NOW)


def test_gather_on_an_empty_database(db):
    status = _gather(db)
    assert status == Status(
        alive_at=None, server_changes_24h=0, last_server_change=None, unknown_7d=0
    )


def test_gather_takes_the_heartbeat_of_the_latest_run(db):
    _run(db, NOW - timedelta(days=2), NOW - timedelta(minutes=1))  # an older run, later alive_at
    _run(db, NOW - timedelta(hours=1), NOW - timedelta(minutes=5))
    assert _gather(db).alive_at == NOW - timedelta(minutes=5)


def test_gather_counts_server_changes_in_the_last_24h_only(db):
    _change(db, NOW - timedelta(hours=1), "flags.a")
    _change(db, NOW - timedelta(hours=1), "flags.b")
    _change(db, NOW - timedelta(hours=23), "flags.c")
    _change(db, NOW - timedelta(hours=25), "flags.d")  # too old
    _change(db, NOW - timedelta(minutes=10), "flags.e", status="flap")  # not a server change
    status = _gather(db)
    assert status.server_changes_24h == 3
    assert status.last_server_change == NOW - timedelta(hours=1)


def test_last_server_change_looks_past_24h(db):
    _change(db, NOW - timedelta(days=3), "flags.a")
    status = _gather(db)
    assert status.server_changes_24h == 0
    assert status.last_server_change == NOW - timedelta(days=3)


def test_gather_counts_unknown_attributions_in_the_last_7_days(db):
    _event(db, NOW - timedelta(days=1), "unknown")
    _event(db, NOW - timedelta(days=6), "unknown")
    _event(db, NOW - timedelta(days=8), "unknown")  # too old
    _event(db, NOW - timedelta(hours=1), "command")
    assert _gather(db).unknown_7d == 2


def _set_version(path, version):
    _exec(path, "UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(version),))


def test_gather_on_a_database_before_per_client_tables(db):
    _exec(db, "DROP TABLE client_flag_changes")
    _set_version(db, 4)
    status = _gather(db)
    assert status.server_changes_24h is None
    assert status.last_server_change is None


def test_a_v5_database_missing_its_table_is_an_error_not_an_old_schema(db):
    # e.g. a locked or damaged database: the figures must not silently disappear
    _exec(db, "DROP TABLE client_flag_changes")
    with pytest.raises(sqlite3.OperationalError):
        _gather(db)


# --- CLI -------------------------------------------------------------------------------------


@pytest.fixture
def cli_db(db, monkeypatch):
    monkeypatch.setenv("CGW_DB", str(db))
    monkeypatch.delenv("NO_COLOR", raising=False)
    return db


def test_cli_line_when_alive_exits_0(cli_db, capsys):
    now = datetime.now(UTC)
    _run(cli_db, now - timedelta(hours=1), now - timedelta(seconds=10))
    assert main(["status", "--line"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("cgw ")
    assert "●" in out
    assert out.count("\n") == 1


def test_cli_line_when_down_exits_1_but_still_prints(cli_db, capsys):
    now = datetime.now(UTC)
    _run(cli_db, now - timedelta(hours=2), now - timedelta(hours=1))
    assert main(["status", "--line"]) == 1
    assert "down 1h" in capsys.readouterr().out


def test_cli_line_honours_no_color(cli_db, capsys, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    main(["status", "--line"])
    assert "\x1b" not in capsys.readouterr().out


def test_cli_line_colours_by_default(cli_db, capsys):
    main(["status", "--line"])
    assert "\x1b[" in capsys.readouterr().out


def test_cli_full_report_has_no_colour(cli_db, capsys):
    main(["status"])
    assert "\x1b" not in capsys.readouterr().out


def test_cli_without_a_database_prints_a_line_and_creates_nothing(tmp_path, monkeypatch, capsys):
    missing = tmp_path / "none.db"
    monkeypatch.setenv("CGW_DB", str(missing))
    monkeypatch.setenv("NO_COLOR", "1")
    assert main(["status", "--line"]) == 1
    assert capsys.readouterr().out == "cgw ✗ no database\n"
    assert not missing.exists()


def test_cli_with_an_unreadable_database_prints_a_line(tmp_path, monkeypatch, capsys):
    bad = tmp_path / "bad.db"
    bad.write_text("not a database")
    monkeypatch.setenv("CGW_DB", str(bad))
    monkeypatch.setenv("NO_COLOR", "1")
    assert main(["status", "--line"]) == 1
    assert capsys.readouterr().out == "cgw ✗ unreadable\n"


def test_cli_full_report_without_a_database_says_where_it_looked(tmp_path, monkeypatch, capsys):
    missing = tmp_path / "none.db"
    monkeypatch.setenv("CGW_DB", str(missing))
    assert main(["status"]) == 1
    assert str(missing) in capsys.readouterr().err


def test_cli_unreadable_line_is_red_when_colour_is_on(tmp_path, monkeypatch, capsys):
    bad = tmp_path / "bad.db"
    bad.write_text("not a database")
    monkeypatch.setenv("CGW_DB", str(bad))
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert main(["status", "--line"]) == 1
    assert capsys.readouterr().out == "\x1b[31mcgw ✗ unreadable\x1b[0m\n"


@pytest.mark.parametrize(("version", "label"), [(2, "old schema"), (99, "upgrade cgw")])
def test_cli_line_names_a_schema_it_cannot_read(cli_db, monkeypatch, capsys, version, label):
    monkeypatch.setenv("NO_COLOR", "1")
    _set_version(cli_db, version)
    assert main(["status", "--line"]) == 1
    assert capsys.readouterr().out == f"cgw ✗ {label}\n"


def test_cli_line_survives_a_malformed_timestamp(cli_db, monkeypatch, capsys):
    monkeypatch.setenv("NO_COLOR", "1")
    _exec(cli_db, "INSERT INTO collector_runs (started_at, alive_at) VALUES ('x', 'garbage')")
    assert main(["status", "--line"]) == 1
    assert capsys.readouterr().out == "cgw ✗ unreadable\n"
