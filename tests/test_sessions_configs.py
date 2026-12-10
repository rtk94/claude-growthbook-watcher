"""`cgw sessions -v` shows each session's request configs and how its betas moved."""

import sqlite3
import time

import pytest
from synthetic import api_request, assistant, write_transcript
from test_sessions_report import blocks

from claude_growthbook_watcher.cli import main

# ADR reading: in -v a session block gains a line starting with "configs" (after indentation) that
# lists the distinct config hashes the session used, each shown by at least its first 8 characters,
# in order of first use; each later config adds a line holding `+<beta>` for every beta it added
# and `-<beta>` for every beta it dropped, relative to the session's *first* config (earliest ts,
# not file order). Without -v none of that appears. A session with no api-request rows is unchanged.

Z = "2026-12-10T{}.000Z"


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    db = tmp_path / "cgw.db"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CGW_DB", str(db))
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    return home, db


def hashes(db, session):
    conn = sqlite3.connect(db)
    try:
        return {
            r[0]: r[1]
            for r in conn.execute(
                "SELECT request_ref, config_hash FROM request_configs WHERE session_id = ?",
                (session,),
            )
        }
    finally:
        conn.close()


def run(capsys, *args):
    capsys.readouterr()
    rc = main(["sessions", *args])
    out = capsys.readouterr()
    return rc, out.out, out.err


@pytest.fixture
def ingested(env):
    home, db = env
    root = home / ".claude"
    first = ("beta-a", "beta-b", "beta-c")
    write_transcript(
        root,
        "sess-mix",
        assistant(msg="mix-1", session="sess-mix", ts=Z.format("09:00:00")),
        # File order differs from time order on purpose: the first *config* is the earliest ts.
        api_request(ref="r3", session="sess-mix", ts=Z.format("09:00:30"), betas=first[::-1]),
        api_request(ref="r2", session="sess-mix", ts=Z.format("09:00:20"),
                    betas=("beta-a", "beta-b", "beta-d")),
        api_request(ref="r1", session="sess-mix", ts=Z.format("09:00:10"), betas=first),
        project="-home-user-mixproj",
    )  # fmt: skip
    write_transcript(
        root,
        "sess-flat",
        assistant(msg="flat-1", session="sess-flat", ts=Z.format("10:00:00")),
        api_request(ref="f1", session="sess-flat", ts=Z.format("10:00:10"), betas=first),
        api_request(ref="f2", session="sess-flat", ts=Z.format("10:00:20"), betas=first[::-1]),
        project="-home-user-flatproj",
    )
    write_transcript(
        root,
        "sess-none",
        assistant(msg="none-1", session="sess-none", ts=Z.format("11:00:00")),
        project="-home-user-noneproj",
    )
    assert main(["ingest"]) == 0
    return home, db


def test_verbose_lists_each_distinct_config_hash_once(ingested, capsys):
    _, db = ingested
    mix = hashes(db, "sess-mix")
    assert len(set(mix.values())) == 2 and mix["r1"] == mix["r3"] != mix["r2"]
    rc, out, _ = run(capsys, "-v")
    assert rc == 0
    block = blocks(out)["-home-user-mixproj"]
    assert block.count(mix["r1"][:8]) == 1
    assert block.count(mix["r2"][:8]) == 1
    assert block.index(mix["r1"][:8]) < block.index(mix["r2"][:8])  # in order of first use


def test_verbose_shows_betas_added_and_removed_relative_to_the_first_config(ingested, capsys):
    rc, out, _ = run(capsys, "-v")
    block = blocks(out)["-home-user-mixproj"]
    assert "+beta-d" in block
    assert "-beta-c" in block
    assert "+beta-a" not in block and "-beta-a" not in block


def test_a_session_that_never_changed_config_shows_one_hash_and_no_changes(ingested, capsys):
    _, db = ingested
    one = set(hashes(db, "sess-flat").values())
    assert len(one) == 1
    _, out, _ = run(capsys, "-v")
    block = blocks(out)["-home-user-flatproj"]
    assert block.count(next(iter(one))[:8]) == 1
    assert "+beta" not in block and "-beta" not in block


def test_a_session_without_requests_is_still_rendered(ingested, capsys):
    rc, out, _ = run(capsys, "-v")
    assert rc == 0
    assert "-home-user-noneproj" in blocks(out)


def test_plain_output_does_not_show_config_detail(ingested, capsys):
    _, db = ingested
    rc, out, _ = run(capsys)
    assert rc == 0
    for h in hashes(db, "sess-mix").values():
        assert h[:8] not in out
    assert "+beta-d" not in out


def test_a_v3_database_without_the_table_still_reports(ingested, capsys):
    """A reader that opened an old database must get a sentence or a report, not a traceback."""
    _, db = ingested
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE request_configs")
    conn.execute("UPDATE meta SET value='3' WHERE key='schema_version'")
    conn.commit()
    conn.close()
    rc, out, err = run(capsys, "-v")
    assert "Traceback" not in err
    assert rc in (0, 1)
