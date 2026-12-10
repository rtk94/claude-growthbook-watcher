"""Tied copies go to the session that started first, whatever the ingest order (ADR 0003, the
"Known limitation: which session a tied copy belongs to" section)."""

import itertools
import sqlite3

import pytest
from synthetic import api_request, assistant, lines, tool_use, user, write_transcript

from claude_growthbook_watcher.ingest import run_ingest

# ADR reading: a "tie" is a request / tool call / mark with the same key and the same ts in two or
# more sessions. It is settled once per `run_ingest`, after all of that run's writes, for the
# session whose earliest record ts (over every row it owns or tied for, in any table) is earliest;
# a session id breaks the last tie (smaller wins), which keeps the stage A rule where nothing else
# separates the sessions. A copy with a strictly earlier ts still wins outright (section 2).
# ADR reading: the alternatives live in a side table the tests never look at: only the final
# owners and the second run writing nothing are asserted.

T = "2026-12-10T10:00:{:02d}.000Z"


def q(db, sql):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql)]
    finally:
        conn.close()


@pytest.fixture
def tree(tmp_path):
    return tmp_path / "claude"


@pytest.fixture
def db(tmp_path):
    return tmp_path / "cgw.db"


def ingest(tree, db, **kw):
    return run_ingest(tree / "projects", db, **kw)


def owners(db) -> dict:
    out = {}
    for table, key in (
        ("requests", "message_id"),
        ("tool_calls", "tool_use_id"),
        ("marks", "uuid"),
    ):
        for row in q(db, f"SELECT {key} AS k, session_id FROM {table}"):
            out[(table, row["k"])] = row["session_id"]
    return out


def shared(session, ts=5):
    """The history every session carries: one request with a tool call, and one prompt."""
    return [
        assistant(msg="dup", session=session, ts=T.format(ts), block=tool_use("tdup", "Bash")),
        user("hello", session=session, ts=T.format(ts), uuid="pdup"),
    ]


def own(session, name, ts):
    return assistant(msg=f"{name}-{session}", session=session, ts=T.format(ts))


# session -> its records. sess-b is the original (earliest record 0); sess-a, whose id sorts first
# (the stage A tie-break), is a successor that copied the history at the same stamps.
HISTORY = {
    "sess-a": [*shared("sess-a"), own("sess-a", "own", 6)],
    "sess-b": [own("sess-b", "own", 0), *shared("sess-b")],
}
WINNER = "sess-b"


def write(tree, session, records):
    return write_transcript(tree, session, *records)


class TestEarliestStartingSessionWins:
    @pytest.mark.parametrize("order", list(itertools.permutations(HISTORY)))
    def test_each_file_in_its_own_run_in_any_order(self, tree, db, order):
        for session in order:
            write(tree, session, HISTORY[session])
            ingest(tree, db)
        got = owners(db)
        assert got[("requests", "dup")] == WINNER
        assert got[("tool_calls", "tdup")] == WINNER
        assert got[("marks", "pdup")] == WINNER

    def test_all_in_one_run(self, tree, db):
        for session, records in HISTORY.items():
            write(tree, session, records)
        ingest(tree, db)
        got = owners(db)
        assert [got[("requests", "dup")], got[("tool_calls", "tdup")], got[("marks", "pdup")]] == [
            WINNER
        ] * 3

    def test_untied_rows_keep_their_own_session(self, tree, db):
        for session, records in HISTORY.items():
            write(tree, session, records)
        ingest(tree, db)
        got = owners(db)
        assert got[("requests", "own-sess-a")] == "sess-a"
        assert got[("requests", "own-sess-b")] == "sess-b"

    def test_the_earlier_starting_sessions_first_records_arrive_in_a_later_run(self, tree, db):
        """After run 1 the two sessions look equal (both start at the copy's stamp); run 2 appends
        an earlier record to sess-b, and the already-stored copy must move without being re-read."""
        write(tree, "sess-a", HISTORY["sess-a"])
        b = write(tree, "sess-b", shared("sess-b"))
        ingest(tree, db)
        assert owners(db)[("requests", "dup")] == "sess-a"  # equal starts: smaller id
        with b.open("a") as handle:
            handle.write(lines(own("sess-b", "early", 0)))
        ingest(tree, db)
        got = owners(db)
        assert got[("requests", "dup")] == "sess-b"
        assert got[("tool_calls", "tdup")] == "sess-b"
        assert got[("marks", "pdup")] == "sess-b"

    def test_a_later_run_can_hand_the_row_back(self, tree, db):
        """Order independence both ways: sess-a gains an even earlier record afterwards."""
        a = write(tree, "sess-a", HISTORY["sess-a"])
        write(tree, "sess-b", HISTORY["sess-b"])
        ingest(tree, db)
        assert owners(db)[("requests", "dup")] == "sess-b"
        with a.open("a") as handle:
            handle.write(lines(own("sess-a", "older", 0)))  # ts 0 == sess-b's earliest
        ingest(tree, db)
        assert owners(db)[("requests", "dup")] == "sess-a"  # equal earliest: smaller id

    def test_equal_earliest_starts_are_settled_by_the_smaller_id(self, tree, db):
        write(tree, "sess-a", HISTORY["sess-a"])
        write(tree, "sess-b", HISTORY["sess-b"])
        write(tree, "sess-c", [*shared("sess-c"), own("sess-c", "first", 0)])
        ingest(tree, db)
        # sess-b and sess-c both start at 0: the smaller id breaks it.
        assert owners(db)[("requests", "dup")] == "sess-b"

    @pytest.mark.parametrize("order", list(itertools.permutations(["sess-a", "sess-b", "sess-c"])))
    def test_three_way_tie_in_any_order(self, tree, db, order):
        starts = {"sess-a": 5, "sess-b": 2, "sess-c": 1}
        for session in order:
            records = [*shared(session), own(session, "first", starts[session])]
            write(tree, session, records)
            ingest(tree, db)
        assert owners(db)[("requests", "dup")] == "sess-c"

    def test_nothing_separates_the_sessions_so_the_smaller_id_wins(self, tree, db):
        for session in ("sess-b", "sess-a"):
            write(tree, session, shared(session))
            ingest(tree, db)
        assert owners(db)[("requests", "dup")] == "sess-a"

    def test_a_strictly_earlier_copy_still_wins_whoever_started_first(self, tree, db):
        write(tree, "sess-b", [own("sess-b", "own", 0), *shared("sess-b", ts=5)])
        write(tree, "sess-a", [*shared("sess-a", ts=4), own("sess-a", "own", 6)])
        ingest(tree, db)
        assert owners(db)[("requests", "dup")] == "sess-a"

    def test_the_same_result_for_every_arrival_pattern(self, tree, db, tmp_path):
        """Compare against a one-shot ingest of the same files."""
        for session, records in HISTORY.items():
            write(tree, session, records)
        ingest(tree, db)
        reference = owners(db)
        for order in itertools.permutations(HISTORY):
            other_tree, other_db = (
                tmp_path / f"t-{'-'.join(order)}",
                tmp_path / f"{'-'.join(order)}.db",
            )
            for session in order:
                write(other_tree, session, HISTORY[session])
                ingest(other_tree, other_db)
            assert owners(other_db) == reference


class TestAfterResolution:
    def test_a_second_run_with_nothing_new_writes_nothing(self, tree, db):
        for session, records in HISTORY.items():
            write(tree, session, records)
        ingest(tree, db)
        again = ingest(tree, db)
        assert again.rows_written == 0
        assert owners(db)[("requests", "dup")] == WINNER

    def test_a_full_reread_keeps_the_resolved_owner(self, tree, db):
        for session, records in HISTORY.items():
            write(tree, session, records)
        ingest(tree, db)
        before = owners(db)
        ingest(tree, db, full=True)
        assert owners(db) == before

    def test_no_row_is_duplicated_or_lost(self, tree, db):
        for session in ("sess-a", "sess-b"):
            write(tree, session, HISTORY[session])
            ingest(tree, db)
        assert q(db, "SELECT COUNT(*) AS n FROM requests")[0]["n"] == 3  # dup + two own
        assert q(db, "SELECT COUNT(*) AS n FROM tool_calls")[0]["n"] == 1
        assert q(db, "SELECT COUNT(*) AS n FROM marks WHERE kind='prompt'")[0]["n"] == 1

    def test_session_totals_follow_the_resolved_owner(self, tree, db):
        for session in ("sess-a", "sess-b"):
            write(tree, session, HISTORY[session])
            ingest(tree, db)
        rows = q(
            db,
            "SELECT session_id, requests_main, prompts, tool_calls FROM session_metrics"
            " ORDER BY session_id",
        )
        assert rows == [
            {"session_id": "sess-a", "requests_main": 1, "prompts": 0, "tool_calls": 0},
            {"session_id": "sess-b", "requests_main": 2, "prompts": 1, "tool_calls": 1},
        ]


class TestRequestConfigsTakePart:
    """An api-request copied into a successor session at the same ts goes to the earlier starter."""

    @pytest.mark.parametrize("order", list(itertools.permutations(["sess-a", "sess-b"])))
    def test_the_earlier_starting_session_wins_though_its_id_is_larger(self, tree, db, order):
        records = {
            "sess-a": [api_request(ref="cfg", session="sess-a", ts="2026-12-10T10:00:05.000Z")],
            "sess-b": [
                own("sess-b", "first", 0),
                api_request(ref="cfg", session="sess-b", ts="2026-12-10T10:00:05.000Z"),
            ],
        }
        for session in order:
            write(tree, session, records[session])
            ingest(tree, db)
        assert q(db, "SELECT session_id FROM request_configs") == [{"session_id": "sess-b"}]

    @pytest.mark.parametrize("order", list(itertools.permutations(["sess-a", "sess-b"])))
    def test_in_one_run_too(self, tree, db, order):
        for session in order:
            records = [api_request(ref="cfg", session=session, ts="2026-12-10T10:00:05.000Z")]
            if session == "sess-b":
                records.insert(0, own("sess-b", "first", 0))
            write(tree, session, records)
        ingest(tree, db)
        assert q(db, "SELECT session_id FROM request_configs") == [{"session_id": "sess-b"}]


class TestFullRereadOfResolvedTies:
    """The owner after resolution must not be taken and handed back within a re-read."""

    def snapshot(self, db):
        tables = ("requests", "tool_calls", "marks", "request_configs", "tie_alternatives")
        return {t: q(db, f"SELECT * FROM {t} ORDER BY 1, 2") for t in tables}

    def test_repeated_full_rereads_write_nothing_and_change_nothing(self, tree, db):
        for session, records in HISTORY.items():
            write(tree, session, records)
        # the tied api-request too: sess-b (larger id) starts first
        for session in HISTORY:
            with (tree / "projects" / "-home-user-proj" / f"{session}.jsonl").open("a") as f:
                f.write(
                    lines(api_request(ref="cfg", session=session, ts="2026-12-10T10:00:05.000Z"))
                )
        ingest(tree, db)
        before = self.snapshot(db)
        assert before["request_configs"][0]["session_id"] == WINNER
        for _ in range(2):
            stats = ingest(tree, db, full=True)
            assert stats.rows_written == 0
            assert self.snapshot(db) == before
