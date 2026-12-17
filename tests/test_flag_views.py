"""The flag-join views: watermarks are computed in SQL, never stored (ADR 0003 section 4)."""

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from claude_growthbook_watcher.records import Facts
from claude_growthbook_watcher.store import Store

# ADR reading: views are named flag_passes (ts, watermark, changes), requests_flagged (every
# `requests` column plus `flags_wm` and `coverage`), session_metrics and session_model_metrics.
# ADR reading: session_metrics exposes session_id, start_ts, end_ts, requests_main, requests_sub,
# prompts, tool_calls, flags_wm_start, flags_wm_settled and flag_passes_during.
# ADR reading: session_model_metrics has one row per (session_id, model) with a `requests` count.
# ADR reading: a request at exactly an event's ts sees that event (`ts <= T`); a pass at exactly a
# session's start_ts is not "during" it, one at exactly end_ts is: the ADR's `(start_ts, end_ts]`.
# ADR reading: the watermark of the baseline is 0 (an integer), distinct from NULL (unknown).
# ADR reading: settings events never move a flag watermark (`source = 'flags'` only).

DAY = datetime(2026, 12, 10, tzinfo=UTC)


def t(hhmmss: str, micro: int = 0) -> str:
    h, m, s = map(int, hhmmss.split(":"))
    moment = DAY + timedelta(hours=h, minutes=m, seconds=s, microseconds=micro)
    return moment.isoformat(timespec="microseconds")


RUNS = [
    # (started, alive, startup_flag_events, reconstructed)
    (t("06:17:15"), t("12:00:00"), None, 1),
    (t("13:00:00"), t("13:30:00"), 0, 0),
    (t("15:00:00"), t("15:30:00"), 2, 0),
]
EVENTS = [  # (id, ts, source, key)
    (1, t("06:26:00"), "flags", "flags.a"),
    (2, t("06:26:00"), "flags", "flags.b"),
    (3, t("07:08:00"), "flags", "flags.a"),
    (4, t("07:30:00"), "settings", "model"),
    (5, t("15:00:01"), "flags", "flags.a"),
    (6, t("15:00:01"), "flags", "flags.c"),
]


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "cgw.db"
    with Store(path):
        pass
    conn = sqlite3.connect(path)
    for started, alive, startup, reconstructed in RUNS:
        conn.execute(
            "INSERT INTO collector_runs (started_at, alive_at, startup_flag_events, reconstructed)"
            " VALUES (?, ?, ?, ?)",
            (started, alive, startup, reconstructed),
        )
    for id_, ts, source, key in EVENTS:
        conn.execute(
            "INSERT INTO events (id, ts, source, key, old_json, new_json, attribution)"
            " VALUES (?, ?, ?, ?, 'false', 'true', 'server')",
            (id_, ts, source, key),
        )
    conn.commit()
    conn.close()
    return path


def req(message_id, session, ts, model="model-x", agent=None):
    return {
        "message_id": message_id, "session_id": session, "ts": ts, "model": model,
        "agent_id": agent, "output_tokens": 10,
    }  # fmt: skip


def put(db, requests=(), marks=(), tool_calls=()):
    with Store(db) as store:
        store.write_facts(
            Facts(requests=list(requests), marks=list(marks), tool_calls=list(tool_calls))
        )


def view(db, sql, params=()):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def test_the_views_exist(db):
    names = {r["name"] for r in view(db, "SELECT name FROM sqlite_master WHERE type='view'")}
    assert {"flag_passes", "requests_flagged", "session_metrics", "session_model_metrics"} <= names


def test_a_database_without_runs_still_opens_and_the_views_answer(tmp_path):
    path = tmp_path / "empty.db"
    with Store(path):
        pass
    put(path, [req("m1", "s", t("10:00:00"))])
    (row,) = view(path, "SELECT flags_wm, coverage FROM requests_flagged")
    assert row == {"flags_wm": None, "coverage": "before_log"}


class TestFlagPasses:
    def test_one_row_per_distinct_flag_timestamp(self, db):
        rows = view(db, "SELECT ts, watermark, changes FROM flag_passes ORDER BY ts")
        assert rows == [
            {"ts": t("06:26:00"), "watermark": 2, "changes": 2},
            {"ts": t("07:08:00"), "watermark": 3, "changes": 1},
            {"ts": t("15:00:01"), "watermark": 6, "changes": 2},
        ]

    def test_settings_events_are_not_flag_passes(self, db):
        assert t("07:30:00") not in {r["ts"] for r in view(db, "SELECT ts FROM flag_passes")}


class TestRequestsFlagged:
    @pytest.mark.parametrize(
        ("ts", "wm", "cov"),
        [
            (t("06:00:00"), None, "before_log"),
            (t("06:17:14", 999999), None, "before_log"),
            (t("06:17:15"), 0, "observed"),  # exactly the first run's start; the baseline is 0
            (t("06:20:00"), 0, "observed"),
            (t("06:25:59", 999999), 0, "observed"),
            (t("06:26:00"), 2, "observed"),  # exactly at the event: ts <= T
            (t("06:30:00"), 2, "observed"),
            (t("07:10:00"), 3, "observed"),
            (t("07:30:00"), 3, "observed"),  # a settings event is not a flag push
            (t("12:00:00"), 3, "observed"),  # alive_at, inclusive; no grace: a later run exists
            (t("12:00:00", 1), 3, "gap_quiet"),
            (t("12:02:00"), 3, "gap_quiet"),
            (t("12:30:00"), 3, "gap_quiet"),
            (t("12:59:59", 999999), 3, "gap_quiet"),
            (t("13:00:00"), 3, "observed"),  # exactly the second run's start
            (t("13:30:00"), 3, "observed"),
            (t("13:30:00", 1), None, "gap_changed"),  # run 2 has a later run: no grace
            (t("13:32:00"), None, "gap_changed"),
            (t("14:00:00"), None, "gap_changed"),
            (t("15:00:05"), 6, "observed"),
            (t("15:32:00"), 6, "observed"),
            (t("15:32:00", 1), None, "down"),
            (t("23:00:00"), None, "down"),
        ],
    )
    def test_watermark_and_coverage(self, db, ts, wm, cov):
        put(db, [req("m1", "s", ts)])
        (row,) = view(db, "SELECT flags_wm, coverage FROM requests_flagged")
        assert (row["flags_wm"], row["coverage"]) == (wm, cov)

    def test_keeps_every_request_column_and_every_row(self, db):
        put(
            db,
            [req("m1", "s", t("10:00:00")), req("m2", "s", t("03:00:00"), model="model-y")],
        )
        rows = view(db, "SELECT message_id, model, session_id, output_tokens FROM requests_flagged")
        assert sorted((r["message_id"], r["model"], r["output_tokens"]) for r in rows) == [
            ("m1", "model-x", 10),
            ("m2", "model-y", 10),
        ]

    def test_the_watermark_is_computed_not_stored(self, db):
        put(db, [req("m1", "s", t("10:00:00"))])
        assert view(db, "SELECT flags_wm FROM requests_flagged")[0]["flags_wm"] == 3
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO events (id, ts, source, key, old_json, new_json, attribution)"
            " VALUES (7, ?, 'flags', 'flags.z', NULL, 'true', 'server')",
            (t("09:00:00"),),
        )
        conn.commit()
        conn.close()
        assert view(db, "SELECT flags_wm FROM requests_flagged")[0]["flags_wm"] == 7

    def test_a_late_run_row_changes_old_coverage(self, db):
        """Coverage is derived, so a gap becomes known once the next run's startup count exists."""
        put(db, [req("m1", "s", t("14:00:00"))])
        conn = sqlite3.connect(db)
        conn.execute("UPDATE collector_runs SET startup_flag_events = 0 WHERE started_at = ?",
                     (t("15:00:00"),))  # fmt: skip
        conn.commit()
        conn.close()
        (row,) = view(db, "SELECT flags_wm, coverage FROM requests_flagged")
        # Quiet gap: the state is unchanged, so 14:00 sees watermark 3; events 5 and 6 are real
        # pushes after the restart.
        assert (row["flags_wm"], row["coverage"]) == (3, "gap_quiet")

    def test_readable_through_a_read_only_store(self, db):
        put(db, [req("m1", "s", t("10:00:00"))])
        with Store(db, read_only=True) as store:
            rows = store._conn.execute("SELECT flags_wm FROM requests_flagged").fetchall()
        assert rows[0][0] == 3


class TestSessionMetrics:
    def session(self, db, sid):
        (row,) = view(db, "SELECT * FROM session_metrics WHERE session_id = ?", (sid,))
        return row

    def test_a_session_before_the_log_has_no_watermarks(self, db):
        put(db, [req("m1", "pre", t("06:00:00")), req("m2", "pre", t("06:05:00"))])
        row = self.session(db, "pre")
        assert (row["flags_wm_start"], row["flags_wm_settled"]) == (None, None)

    def test_a_session_between_two_pushes_gets_the_earlier_pushs_watermark(self, db):
        put(db, [req("m1", "mid", t("06:40:00")), req("m2", "mid", t("07:20:00"))])
        row = self.session(db, "mid")
        assert (row["flags_wm_start"], row["flags_wm_settled"]) == (2, 2)
        assert row["flag_passes_during"] == 1  # the 07:08 push

    def test_a_session_whose_own_startup_causes_the_push_has_two_watermarks(self, db):
        # Starts 06:25:30; the 06:26:00 push lands 30 s in, inside the 60 s settling window.
        put(db, [req("m1", "own", t("06:25:30")), req("m2", "own", t("06:30:00"))])
        row = self.session(db, "own")
        assert (row["flags_wm_start"], row["flags_wm_settled"]) == (0, 2)
        assert row["flag_passes_during"] == 1

    def test_the_settled_watermark_is_exactly_sixty_seconds_after_start(self, db):
        put(db, [req("m1", "edge", t("06:25:00")), req("m2", "edge", t("06:30:00"))])
        assert self.session(db, "edge")["flags_wm_settled"] == 2  # 06:26:00 == start + 60 s
        put(db, [req("m3", "late", t("06:24:59", 999999)), req("m4", "late", t("06:30:00"))])
        assert self.session(db, "late")["flags_wm_settled"] == 0  # one microsecond short

    def test_a_pass_at_start_is_not_during_and_a_pass_at_end_is(self, db):
        put(db, [req("m1", "a", t("06:26:00")), req("m2", "a", t("06:27:00"))])
        assert self.session(db, "a")["flag_passes_during"] == 0
        assert self.session(db, "a")["flags_wm_start"] == 2
        put(db, [req("m3", "b", t("07:00:00")), req("m4", "b", t("07:08:00"))])
        assert self.session(db, "b")["flag_passes_during"] == 1

    def test_two_events_of_one_pass_count_once(self, db):
        put(db, [req("m1", "p", t("06:00:00")), req("m2", "p", t("06:30:00"))])
        assert self.session(db, "p")["flag_passes_during"] == 1  # ids 1 and 2 share a ts

    def test_a_settings_change_is_not_a_flag_pass(self, db):
        # 07:08 is a flag pass, 07:30 a settings change.
        put(db, [req("m1", "s", t("07:00:00")), req("m2", "s", t("07:40:00"))])
        assert self.session(db, "s")["flag_passes_during"] == 1

    def test_passes_are_counted_by_a_range_search_not_a_scan_of_the_log(self, db):
        # Issue #31: grouping every flag event once per session made this quadratic in log length.
        plan = [r["detail"] for r in view(db, "EXPLAIN QUERY PLAN SELECT * FROM session_metrics")]
        assert any("events_flags_ts (source=? AND ts>? AND ts<?)" in line for line in plan), plan
        assert not any("flag_passes" in line for line in plan), plan

    def test_a_settled_time_that_falls_in_a_gap_has_no_watermark(self, db):
        # 13:29:30 is observed (run 2 alive until 13:30); 13:30:30 is in the gap before run 3,
        # whose startup pass found changes.
        put(db, [req("m1", "g", t("13:29:30")), req("m2", "g", t("13:40:00"))])
        row = self.session(db, "g")
        assert (row["flags_wm_start"], row["flags_wm_settled"]) == (3, None)

    def test_counts_main_and_sub_requests_prompts_and_tools(self, db):
        put(
            db,
            [
                req("m1", "c", t("10:00:00")),
                req("m2", "c", t("10:01:00"), model="model-y"),
                req("m3", "c", t("10:02:00"), agent="ag1"),
            ],
            marks=[
                {"uuid": "u1", "session_id": "c", "ts": t("10:00:00"), "kind": "prompt"},
                {"uuid": "u2", "session_id": "c", "ts": t("10:01:00"), "kind": "prompt"},
                {"uuid": "u3", "session_id": "c", "ts": t("10:01:30"), "kind": "command"},
            ],
            tool_calls=[
                {
                    "tool_use_id": "t1",
                    "message_id": "m1",
                    "session_id": "c",
                    "ts": t("10:00:00"),
                    "name": "Read",
                },
            ],  # fmt: skip
        )
        row = self.session(db, "c")
        assert (row["requests_main"], row["requests_sub"], row["prompts"], row["tool_calls"]) == (
            2,
            1,
            2,
            1,
        )
        assert row["start_ts"] == t("10:00:00")
        assert row["end_ts"] == t("10:02:00")

    def test_per_model_rows(self, db):
        put(
            db,
            [
                req("m1", "c", t("10:00:00")),
                req("m2", "c", t("10:01:00"), model="model-y"),
                req("m3", "c", t("10:02:00")),
            ],
        )
        rows = view(db, "SELECT model, requests FROM session_model_metrics WHERE session_id='c'")
        assert sorted((r["model"], r["requests"]) for r in rows) == [
            ("model-x", 2),
            ("model-y", 1),
        ]

    def test_a_session_with_only_marks_still_appears(self, db):
        put(
            db, [], marks=[{"uuid": "u1", "session_id": "m", "ts": t("10:00:00"), "kind": "prompt"}]
        )
        row = self.session(db, "m")
        assert row["prompts"] == 1 and row["start_ts"] == t("10:00:00")
