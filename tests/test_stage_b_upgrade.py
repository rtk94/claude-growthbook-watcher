"""Databases from earlier builds upgrade to the current schema with their rows intact."""

import sqlite3

import pytest

from claude_growthbook_watcher.store import _V1, _V2, SCHEMA_VERSION, Store


def build(path, *, version):
    conn = sqlite3.connect(path)
    for statement in (*_V1, *(_V2 if version == 2 else ())):
        conn.execute(statement)
    conn.execute(f"INSERT INTO meta VALUES ('schema_version', '{version}')")
    conn.execute(
        "INSERT INTO state VALUES ('flags', 'flags.a', 'true', '2026-12-10T06:17:15+00:00')"
    )
    if version == 2:
        # Evidence the old collector was alive past the session, so the seeded run covers it.
        conn.execute("INSERT INTO meta VALUES ('seen.flags', '2026-12-10T07:30:00.000000+00:00')")
        conn.execute(
            "INSERT INTO requests (message_id, session_id, ts, model) VALUES"
            " ('m1', 's1', '2026-12-10T07:00:00.000000+00:00', 'model-x')"
        )
        conn.execute(
            "INSERT INTO marks (uuid, session_id, ts, kind) VALUES"
            " ('u1', 's1', '2026-12-10T07:00:01.000000+00:00', 'prompt')"
        )
    conn.commit()
    conn.close()


def test_a_v2_database_upgrades_to_current_with_rows_intact(tmp_path):
    db = tmp_path / "cgw.db"
    build(db, version=2)
    with Store(db) as store:
        assert store.schema_version() == SCHEMA_VERSION
        names = {r["name"] for r in store.rows("SELECT name FROM sqlite_master")}
        assert {"tie_alternatives", "events_flags_ts", "session_metrics"} <= names  # the v3 objects
        assert store.load_state("flags") == {"flags.a": True}
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT message_id FROM requests").fetchall() == [("m1",)]
        assert conn.execute("SELECT uuid FROM marks").fetchall() == [("u1",)]
        (row,) = conn.execute("SELECT session_id, prompts, flags_wm_start FROM session_metrics")
        assert row == ("s1", 1, 0)
        runs = conn.execute("SELECT started_at, reconstructed FROM collector_runs").fetchall()
        assert runs == [("2026-12-10T06:17:15.000000+00:00", 1)]
    finally:
        conn.close()


def test_a_v1_database_reaches_current_in_one_open(tmp_path):
    db = tmp_path / "cgw.db"
    build(db, version=1)
    with Store(db) as store:
        assert store.schema_version() == SCHEMA_VERSION
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM collector_runs").fetchone() == (1,)
    conn.close()


def test_upgrading_twice_changes_nothing(tmp_path):
    db = tmp_path / "cgw.db"
    build(db, version=2)
    for _ in range(3):
        with Store(db):
            pass
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM collector_runs").fetchone() == (1,)
    conn.close()


@pytest.mark.parametrize("version", [5, 6])
def test_a_database_with_older_views_gets_the_current_ones_and_keeps_its_offsets(tmp_path, version):
    def views(path):
        conn = sqlite3.connect(path)
        try:
            return dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'view'"))
        finally:
            conn.close()

    fresh, db = tmp_path / "fresh.db", tmp_path / "cgw.db"
    for path in (fresh, db):
        with Store(path):
            pass
    conn = sqlite3.connect(db)
    conn.execute("DROP VIEW session_metrics")
    conn.execute("CREATE VIEW session_metrics AS SELECT 'old' AS session_id")  # a stale view
    conn.execute(f"UPDATE meta SET value = '{version}' WHERE key = 'schema_version'")
    conn.execute(
        "INSERT INTO transcript_files (path, dev, inode, size, mtime_ns, offset)"
        " VALUES ('/x/a.jsonl', 1, 2, 300, 12345, 300)"
    )
    conn.commit()
    files = conn.execute("SELECT * FROM transcript_files").fetchall()
    conn.close()

    with Store(db) as store:
        assert store.schema_version() == SCHEMA_VERSION == 7
    assert views(db) == views(fresh)
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT * FROM transcript_files").fetchall() == files
    conn.close()
