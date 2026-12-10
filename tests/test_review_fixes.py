"""Stage B review fixes: index use, v3 upgrade re-read, tie edge cases, NULL startup counts."""

import sqlite3

import pytest
from synthetic import assistant, lines, tool_use, user, write_transcript
from test_flag_views import req, t, view
from test_store_v2 import V1_DDL

from claude_growthbook_watcher.ingest import run_ingest
from claude_growthbook_watcher.records import Facts
from claude_growthbook_watcher.store import _V1, _V2, Store

T = "2026-12-10T10:00:{:02d}.000Z"


def q(db, sql):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql)]
    finally:
        conn.close()


class TestIndexedWatermarkLookup:
    def test_the_view_query_plan_uses_the_events_index(self, tmp_path):
        db = tmp_path / "cgw.db"
        with Store(db):
            pass
        conn = sqlite3.connect(db)
        plan = " ".join(
            row[3]
            for row in conn.execute("EXPLAIN QUERY PLAN SELECT flags_wm FROM requests_flagged")
        )
        conn.close()
        assert "events_flags_ts" in plan

    def test_the_watermark_still_picks_the_newest_id_at_a_shared_timestamp(self, tmp_path):
        db = tmp_path / "cgw.db"
        with Store(db):
            pass
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO collector_runs (started_at, alive_at, startup_flag_events)"
            " VALUES (?, ?, 0)", (t("06:00:00"), t("23:00:00")),
        )  # fmt: skip
        for id_ in (4, 9, 7):  # inserted out of id order, one ts
            conn.execute(
                "INSERT INTO events (id, ts, source, key, new_json, attribution)"
                " VALUES (?, ?, 'flags', 'k', 'true', 'server')", (id_, t("07:00:00")),
            )  # fmt: skip
        conn.commit()
        conn.close()
        with Store(db) as store:
            store.write_facts(Facts(requests=[req("m", "s", t("08:00:00"))]))
        assert view(db, "SELECT flags_wm FROM requests_flagged")[0]["flags_wm"] == 9


class TestV2UpgradeRereadsTranscripts:
    def test_offsets_are_reset_so_existing_ties_get_resolved(self, tmp_path):
        db = tmp_path / "cgw.db"
        conn = sqlite3.connect(db)
        for statement in (*_V1, *_V2):
            conn.execute(statement)
        conn.execute("INSERT INTO meta VALUES ('schema_version', '2')")
        conn.execute(
            "INSERT INTO transcript_files (path, dev, inode, size, mtime_ns, offset)"
            " VALUES ('/x/a.jsonl', 1, 2, 300, 400, 300)"
        )
        conn.commit()
        conn.close()
        with Store(db) as store:
            (row,) = store.transcript_files().values()
        assert (row["offset"], row["size"], row["mtime_ns"]) == (0, None, None)

    def test_a_v1_database_has_nothing_to_reset_and_opens(self, tmp_path):
        db = tmp_path / "cgw.db"
        conn = sqlite3.connect(db)
        for ddl in V1_DDL:
            conn.execute(ddl)
        conn.execute("INSERT INTO meta VALUES ('schema_version', '1')")
        conn.commit()
        conn.close()
        with Store(db) as store:
            assert store.transcript_files() == {}

    def test_opening_a_current_database_does_not_reset_offsets(self, tmp_path):
        db = tmp_path / "cgw.db"
        with Store(db) as store:
            store.write_facts(Facts(), {"path": "/x/a", "dev": 1, "inode": 2, "size": 5,
                                        "mtime_ns": 6, "offset": 5})  # fmt: skip
        with Store(db) as store:
            assert store.transcript_files()["/x/a"]["offset"] == 5


def shared(session, ts=5):
    return [
        assistant(msg="dup", session=session, ts=T.format(ts), block=tool_use("tdup", "Bash")),
        user("hello", session=session, ts=T.format(ts), uuid="pdup"),
    ]


def own(session, name, ts):
    return assistant(msg=f"{name}-{session}", session=session, ts=T.format(ts))


class TestTieEdgeCases:
    def test_a_strictly_earlier_copy_arriving_after_a_tie_takes_the_row(self, tmp_path):
        tree, db = tmp_path / "claude", tmp_path / "cgw.db"
        write_transcript(tree, "sess-a", *shared("sess-a", 5))
        write_transcript(tree, "sess-b", *shared("sess-b", 5))
        run_ingest(tree / "projects", db)  # A and B tie at ts 5
        write_transcript(tree, "sess-c", *shared("sess-c", 4))
        run_ingest(tree / "projects", db)
        (row,) = q(db, "SELECT session_id, ts FROM requests WHERE message_id = 'dup'")
        assert row == {"session_id": "sess-c", "ts": "2026-12-10T10:00:04.000000+00:00"}
        (call,) = q(db, "SELECT session_id, ts FROM tool_calls")
        assert call["session_id"] == "sess-c" and call["ts"].endswith("10:00:04.000000+00:00")


class TestMovedCountsNetOwnerChanges:
    def test_a_swap_and_swap_back_is_not_a_move(self, tmp_path):
        tree, db = tmp_path / "claude", tmp_path / "cgw.db"
        # sess-b is the original (earliest record at 0); sess-a, whose id sorts first, copied it.
        write_transcript(tree, "sess-b", own("sess-b", "own", 0), *shared("sess-b"))
        run_ingest(tree / "projects", db)
        write_transcript(tree, "sess-a", *shared("sess-a"), own("sess-a", "own", 6))
        second = run_ingest(tree / "projects", db)
        # Stage A's rule hands dup to sess-a (smaller id) and resolution hands it back: no change.
        assert second.moved == 0
        owner = q(db, "SELECT session_id FROM requests WHERE message_id = 'dup'")
        assert owner == [{"session_id": "sess-b"}]

    def test_a_real_move_is_counted_once(self, tmp_path):
        tree, db = tmp_path / "claude", tmp_path / "cgw.db"
        write_transcript(tree, "sess-a", *shared("sess-a"), own("sess-a", "own", 6))
        first = run_ingest(tree / "projects", db)
        assert first.moved == 0
        b = write_transcript(tree, "sess-b", *shared("sess-b"))
        run_ingest(tree / "projects", db)
        with b.open("a") as handle:
            handle.write(lines(own("sess-b", "early", 0)))
        stats = run_ingest(tree / "projects", db)
        # request, tool call and prompt move from sess-a to sess-b
        assert stats.moved == 3


class TestNullStartupCountInViews:
    @pytest.fixture
    def db(self, tmp_path):
        path = tmp_path / "cgw.db"
        with Store(path):
            pass
        conn = sqlite3.connect(path)
        for started, alive, startup in (
            (t("06:00:00"), t("07:00:00"), None),
            (t("09:00:00"), t("10:00:00"), None),  # crashed before recording its count
        ):
            conn.execute(
                "INSERT INTO collector_runs (started_at, alive_at, startup_flag_events)"
                " VALUES (?, ?, ?)", (started, alive, startup),
            )  # fmt: skip
        conn.execute(
            "INSERT INTO events (id, ts, source, key, new_json, attribution)"
            " VALUES (1, ?, 'flags', 'k', 'true', 'server')", (t("06:30:00"),),
        )  # fmt: skip
        conn.commit()
        conn.close()
        return path

    def test_an_unknown_startup_count_is_a_changed_gap_with_no_watermark(self, db):
        with Store(db) as store:
            store.write_facts(Facts(requests=[req("m", "s", t("08:00:00"))]))
        (row,) = view(db, "SELECT flags_wm, coverage FROM requests_flagged")
        assert (row["flags_wm"], row["coverage"]) == (None, "gap_changed")
