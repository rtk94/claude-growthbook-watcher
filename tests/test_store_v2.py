"""Schema version 2: new tables, order-independent upserts, migration from version 1."""

import itertools
import json
import sqlite3

import pytest
from claude_growthbook_watcher.records import Facts

from claude_growthbook_watcher.store import SCHEMA_VERSION, Store

# ADR reading: Store.write_facts(facts: Facts, file_state: dict | None = None) -> int writes the
# facts and, in the same transaction, the transcript_files row described by `file_state` (keys:
# path, dev, inode, size, mtime_ns, offset). It returns the number of rows inserted or changed, so
# re-writing identical facts returns 0. Dict keys in facts are the ADR section 6 column names;
# omitted columns are NULL.

V1_DDL = (
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE state (source TEXT NOT NULL, key TEXT NOT NULL, value_json TEXT NOT NULL,"
    " updated_at TEXT NOT NULL, PRIMARY KEY (source, key)) WITHOUT ROWID",
    "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,"
    " source TEXT NOT NULL, key TEXT NOT NULL, old_json TEXT, new_json TEXT, cc_version TEXT,"
    " fetched_at TEXT, attribution TEXT NOT NULL, detail TEXT)",
)


def req(message_id="m1", session="s1", ts="2026-12-10T10:00:00.000000+00:00", **kw):
    return {"message_id": message_id, "session_id": session, "ts": ts, "model": "model-x", **kw}


def rows(path, sql):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql)]
    finally:
        conn.close()


@pytest.fixture
def db(tmp_path):
    return tmp_path / "cgw.db"


def test_schema_version_is_2():
    assert SCHEMA_VERSION == 2


def test_fresh_database_has_the_v2_tables(db):
    with Store(db) as store:
        assert store.schema_version() == 2
    names = {r["name"] for r in rows(db, "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {
        "sessions",
        "requests",
        "tool_calls",
        "tool_results",
        "marks",
        "transcript_files",
        "collector_runs",
    } <= names
    assert "request_configs" not in names  # stage C


def test_stage_a_creates_no_views(db):
    with Store(db):
        pass
    assert rows(db, "SELECT name FROM sqlite_master WHERE type='view'") == []


class TestMigrationFromV1:
    def build_v1(self, db):
        conn = sqlite3.connect(db)
        for ddl in V1_DDL:
            conn.execute(ddl)
        conn.execute("INSERT INTO meta VALUES ('schema_version', '1')")
        conn.execute("INSERT INTO meta VALUES ('seen.flags', '1')")
        conn.execute("INSERT INTO state VALUES ('flags', 'flags.a', 'true', '2026-12-10T06:17:15')")
        conn.execute(
            "INSERT INTO events (ts, source, key, old_json, new_json, attribution)"
            " VALUES ('2026-12-10T06:30:00+00:00', 'flags', 'flags.a', NULL, 'true', 'server')"
        )
        conn.commit()
        conn.close()

    def test_keeps_state_events_and_meta(self, db):
        self.build_v1(db)
        with Store(db) as store:
            assert store.schema_version() == 2
            assert store.load_state("flags") == {"flags.a": True}
            assert store.get_marker("seen.flags") == "1"
            (event,) = store.query_events()
            assert (event.key, event.new, event.attribution) == ("flags.a", True, "server")
        names = {r["name"] for r in rows(db, "SELECT name FROM sqlite_master")}
        assert {"requests", "marks", "transcript_files"} <= names

    def test_migrating_twice_changes_nothing(self, db):
        self.build_v1(db)
        with Store(db):
            pass
        with Store(db) as store:
            assert store.schema_version() == 2
            assert len(store.query_events()) == 1

    def test_a_v1_reader_style_query_still_works_on_the_migrated_db(self, db):
        self.build_v1(db)
        with Store(db):
            pass
        assert rows(db, "SELECT COUNT(*) AS n FROM events")[0]["n"] == 1

    def test_newer_schema_is_refused(self, db):
        with Store(db):
            pass
        conn = sqlite3.connect(db)
        conn.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
        conn.commit()
        conn.close()
        with pytest.raises(RuntimeError, match="newer"):
            Store(db)


class TestUpsertOwnership:
    def written(self, db):
        return rows(db, "SELECT * FROM requests ORDER BY message_id")

    def test_inserts_a_request(self, db):
        with Store(db) as store:
            assert store.write_facts(Facts(requests=[req(input_tokens=5)])) == 1
        (row,) = self.written(db)
        assert row["input_tokens"] == 5 and row["output_tokens"] is None

    def test_identical_rewrite_changes_nothing(self, db):
        facts = Facts(requests=[req()], marks=[mark("u1")], tool_calls=[call("t1")])
        with Store(db) as store:
            assert store.write_facts(facts) == 3
            assert store.write_facts(facts) == 0

    def test_strictly_earlier_ts_replaces_the_row(self, db):
        with Store(db) as store:
            store.write_facts(Facts(requests=[req(session="s-late", ts=T2)]))
            assert store.write_facts(Facts(requests=[req(session="s-early", ts=T1)])) == 1
        (row,) = self.written(db)
        assert (row["session_id"], row["ts"]) == ("s-early", T1)

    def test_later_ts_never_replaces(self, db):
        with Store(db) as store:
            store.write_facts(Facts(requests=[req(session="s-early", ts=T1)]))
            assert store.write_facts(Facts(requests=[req(session="s-late", ts=T2)])) == 0
        assert self.written(db)[0]["session_id"] == "s-early"

    def test_same_ts_smaller_session_id_wins(self, db):
        with Store(db) as store:
            store.write_facts(Facts(requests=[req(session="s-b", ts=T1)]))
            store.write_facts(Facts(requests=[req(session="s-a", ts=T1)]))
            assert store.write_facts(Facts(requests=[req(session="s-c", ts=T1)])) == 0
        assert self.written(db)[0]["session_id"] == "s-a"

    @pytest.mark.parametrize("order", list(itertools.permutations(range(4))))
    def test_any_order_gives_the_same_row(self, tmp_path, order):
        copies = [
            req(session="s-d", ts=T3),
            req(session="s-b", ts=T1),
            req(session="s-a", ts=T1),
            req(session="s-c", ts=T2),
        ]
        with Store(tmp_path / f"{order}.db") as store:
            for i in order:
                store.write_facts(Facts(requests=[copies[i]]))
        (row,) = rows(tmp_path / f"{order}.db", "SELECT session_id, ts FROM requests")
        assert (row["session_id"], row["ts"]) == ("s-a", T1)

    def test_whole_row_is_replaced_not_merged(self, db):
        with Store(db) as store:
            store.write_facts(Facts(requests=[req(ts=T2, effort="low", input_tokens=1)]))
            store.write_facts(Facts(requests=[req(ts=T1, input_tokens=9)]))
        (row,) = self.written(db)
        assert row["input_tokens"] == 9 and row["effort"] is None

    def test_tool_calls_and_marks_follow_the_same_rule(self, db):
        with Store(db) as store:
            store.write_facts(Facts(tool_calls=[call("t1", session="s-b", ts=T2)]))
            store.write_facts(Facts(tool_calls=[call("t1", session="s-a", ts=T1)]))
            store.write_facts(Facts(marks=[mark("u1", session="s-b", ts=T2)]))
            store.write_facts(Facts(marks=[mark("u1", session="s-a", ts=T1)]))
        assert rows(db, "SELECT session_id FROM tool_calls") == [{"session_id": "s-a"}]
        assert rows(db, "SELECT session_id FROM marks") == [{"session_id": "s-a"}]

    def test_tool_result_is_keyed_by_tool_use_id(self, db):
        with Store(db) as store:
            store.write_facts(Facts(tool_results=[{"tool_use_id": "t1", "ts": T2, "is_error": 0}]))
            store.write_facts(Facts(tool_results=[{"tool_use_id": "t1", "ts": T1, "is_error": 1}]))
        assert rows(db, "SELECT * FROM tool_results") == [
            {"tool_use_id": "t1", "ts": T1, "is_error": 1}
        ]

    def test_absent_is_error_stays_null(self, db):
        with Store(db) as store:
            store.write_facts(Facts(tool_results=[{"tool_use_id": "t1", "ts": T1}]))
        assert rows(db, "SELECT is_error FROM tool_results") == [{"is_error": None}]


class TestSessions:
    def test_partial_updates_merge_and_do_not_clobber_with_null(self, db):
        with Store(db) as store:
            store.write_facts(Facts(sessions=[{"session_id": "s1", "project": "-home-user-p"}]))
            store.write_facts(Facts(sessions=[{"session_id": "s1", "cost_usd": 2.5}]))
            store.write_facts(Facts(sessions=[{"session_id": "s1", "derived_from": "s0"}]))
        (row,) = rows(db, "SELECT * FROM sessions")
        assert row["project"] == "-home-user-p"
        assert row["cost_usd"] == 2.5
        assert row["derived_from"] == "s0"

    def test_cost_state_is_last_write_wins(self, db):
        with Store(db) as store:
            store.write_facts(Facts(sessions=[{"session_id": "s1", "cost_usd": 3.0}]))
            store.write_facts(Facts(sessions=[{"session_id": "s1", "cost_usd": 1.0}]))
        assert rows(db, "SELECT cost_usd FROM sessions") == [{"cost_usd": 1.0}]


class TestFileState:
    FILE = {"path": "/p/a.jsonl", "dev": 1, "inode": 2, "size": 30, "mtime_ns": 5, "offset": 30}

    def test_file_state_is_written_with_the_facts(self, db):
        with Store(db) as store:
            store.write_facts(Facts(requests=[req()]), self.FILE)
        (row,) = rows(db, "SELECT * FROM transcript_files")
        assert {k: row[k] for k in self.FILE} == self.FILE
        assert row["missing_since"] is None

    def test_file_state_updates_in_place(self, db):
        with Store(db) as store:
            store.write_facts(Facts(), self.FILE)
            store.write_facts(Facts(), {**self.FILE, "offset": 60, "size": 60})
        assert rows(db, "SELECT offset, size FROM transcript_files") == [{"offset": 60, "size": 60}]

    def test_a_failed_write_leaves_neither_facts_nor_offset(self, db):
        bad = Facts(requests=[req()], marks=[{"uuid": "u1"}])  # marks need session_id/ts/kind
        with Store(db) as store, pytest.raises((sqlite3.Error, KeyError, ValueError)):
            store.write_facts(bad, self.FILE)
        assert rows(db, "SELECT * FROM requests") == []
        assert rows(db, "SELECT * FROM transcript_files") == []

    def test_data_json_round_trips_as_text(self, db):
        with Store(db) as store:
            store.write_facts(Facts(marks=[mark("u1", data_json=json.dumps({"durationMs": 5}))]))
        (row,) = rows(db, "SELECT data_json FROM marks")
        assert json.loads(row["data_json"]) == {"durationMs": 5}


T1 = "2026-12-10T10:00:00.000000+00:00"
T2 = "2026-12-10T10:00:01.000000+00:00"
T3 = "2026-12-10T10:00:02.000000+00:00"


def mark(uuid, session="s1", ts=T1, kind="prompt", **kw):
    return {"uuid": uuid, "session_id": session, "ts": ts, "kind": kind, **kw}


def call(tool_use_id, session="s1", ts=T1):
    return {
        "tool_use_id": tool_use_id,
        "message_id": "m1",
        "session_id": session,
        "ts": ts,
        "name": "Read",
    }
