"""`cgw ingest`."""

import fcntl
import shutil
import sqlite3

import pytest
from synthetic import assistant, write_transcript

from claude_growthbook_watcher.cli import main

# ADR reading: `cgw ingest [--full]` reads $HOME/.claude/projects, writes to $CGW_DB, prints a
# one-line summary containing the number of rows written, exits 0, and exits 1 with
# "already running" when another ingest holds `<db>.ingest.lock`.


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    db = tmp_path / "cgw.db"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CGW_DB", str(db))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    write_transcript(home / ".claude", "sess-a", assistant(msg="m1"), assistant(msg="m2"))
    return home, db


def count(db) -> int:
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
    finally:
        conn.close()


def test_ingest_writes_requests_and_says_how_many(env, capsys):
    _, db = env
    assert main(["ingest"]) == 0
    assert count(db) == 2
    assert "rows" in capsys.readouterr().out.lower()


def test_second_run_reports_nothing_new(env, capsys):
    main(["ingest"])
    capsys.readouterr()
    assert main(["ingest"]) == 0
    assert " 0 " in capsys.readouterr().out


def test_full_flag_is_accepted_and_idempotent(env):
    _, db = env
    main(["ingest"])
    assert main(["ingest", "--full"]) == 0
    assert count(db) == 2


def test_does_not_touch_the_transcripts(env):
    home, _ = env
    path = home / ".claude" / "projects" / "-home-user-proj" / "sess-a.jsonl"
    before = (path.stat().st_mtime_ns, path.read_bytes())
    main(["ingest"])
    assert (path.stat().st_mtime_ns, path.read_bytes()) == before


def test_second_instance_exits_nonzero_saying_so(env, capsys):
    _, db = env
    main(["ingest"])  # creates the db and lock path
    with open(str(db) + ".ingest.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert main(["ingest"]) == 1
    out = capsys.readouterr()
    assert "already running" in (out.out + out.err).lower()


def test_ingest_appears_in_help(capsys):
    with pytest.raises(SystemExit):
        main(["--help"])
    assert "ingest" in capsys.readouterr().out


def test_summary_line_reports_ties_and_moves(env, capsys):
    home, _ = env
    for sid in ("sess-x", "sess-y"):  # the same request, same ts, in two sessions: a tie
        write_transcript(
            home / ".claude", sid, assistant(msg="tied", session=sid, ts="2026-12-10T10:05:00Z")
        )
    assert main(["ingest"]) == 0
    out = capsys.readouterr().out
    assert "1 ties" in out and "0 moved" in out


def test_missing_projects_directory_exits_one_with_the_path(env, capsys):
    home, db = env
    shutil.rmtree(home / ".claude" / "projects")
    assert main(["ingest"]) == 1
    err = capsys.readouterr().err
    assert f"projects directory not found: {home / '.claude' / 'projects'}" in err
