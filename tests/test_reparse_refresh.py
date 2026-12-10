"""A re-read (`ingest --full`) refreshes stored rows when the parser's output changed."""

import itertools
import json
import sqlite3

import pytest
from synthetic import api_request, assistant, tool_use, user, write_transcript

from claude_growthbook_watcher import ingest as ingest_module
from claude_growthbook_watcher.ingest import run_ingest

# ADR reading: a row with the same key, ts and owning session as the stored one replaces the
# stored non-key columns when they differ; an identical row is no write.


def q(db, sql):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql).fetchall()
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


@pytest.fixture
def seeded(tree, db):
    write_transcript(
        tree,
        "sess-a",
        assistant(msg="m1", block=tool_use("t1", "Read")),
        user("hi", uuid="p1"),
        api_request(ref="r1"),
    )
    ingest(tree, db)


def patch_parser(monkeypatch):
    real = ingest_module.facts_from_record

    def changed(record, **kw):
        facts = real(record, **kw)
        for row in facts.request_configs:
            row["max_tokens"] = 99999
        for row in facts.requests:
            row["output_tokens"] = 999
        for row in facts.tool_calls:
            row["name"] = "Renamed"
        for row in facts.marks:
            row["kind"] = "zz-kind"
        return facts

    monkeypatch.setattr(ingest_module, "facts_from_record", changed)


def test_a_full_reread_updates_every_fact_table(seeded, tree, db, monkeypatch):
    patch_parser(monkeypatch)
    assert ingest(tree, db, full=True).rows_written >= 4
    assert q(db, "SELECT max_tokens FROM request_configs") == [(99999,)]
    assert q(db, "SELECT output_tokens FROM requests") == [(999,)]
    assert q(db, "SELECT name FROM tool_calls") == [("Renamed",)]
    assert q(db, "SELECT kind FROM marks") == [("zz-kind",)]


def test_a_second_identical_full_reread_writes_nothing(seeded, tree, db, monkeypatch):
    patch_parser(monkeypatch)
    ingest(tree, db, full=True)
    assert ingest(tree, db, full=True).rows_written == 0


def test_an_unchanged_reread_writes_nothing(seeded, tree, db):
    assert ingest(tree, db, full=True).rows_written == 0


def test_the_owner_does_not_change_on_a_refresh(seeded, tree, db, monkeypatch):
    patch_parser(monkeypatch)
    ingest(tree, db, full=True)
    assert q(db, "SELECT session_id FROM requests") == [("sess-a",)]


SPLIT = {
    "a": {"stop_reason": "end_turn", "usage": {}, "thinkingDurationMs": None},
    "b": {
        "stop_reason": None,
        "usage": {"input_tokens": 10, "output_tokens": 20},
        "thinkingDurationMs": None,
    },
    "c": {
        "stop_reason": None,
        "usage": {"cache_read_input_tokens": 300},
        "thinkingDurationMs": 1200,
    },
}
FILLED = ("end_turn", 10, 20, 300, 1200)
SELECT = (
    "SELECT stop_reason, input_tokens, output_tokens, cache_read_tokens, thinking_ms FROM requests"
)


@pytest.mark.parametrize("order", list(itertools.permutations("abc")))
def test_split_records_of_one_message_merge_whatever_the_order(tree, db, order):
    """One message id written as several records at one ts, each with part of the fields."""
    write_transcript(tree, "sess-a", *[assistant(msg="split", **SPLIT[k]) for k in order])
    ingest(tree, db)
    assert q(db, SELECT) == [FILLED]
    assert ingest(tree, db, full=True).rows_written == 0
    assert ingest(tree, db, full=True).rows_written == 0
    assert q(db, SELECT) == [FILLED]


def test_split_records_across_chunks_merge_too(tree, db):
    write_transcript(tree, "sess-a", *[assistant(msg="split", **SPLIT[k]) for k in "cab"])
    ingest(tree, db, chunk_rows=1)
    assert q(db, SELECT) == [FILLED]
    assert ingest(tree, db, full=True, chunk_rows=1).rows_written == 0


def cost(total, lines_added):
    return {
        "type": "cost-state",
        "sessionId": "sess-a",
        "totalCostUSD": total,
        "totalLinesAdded": lines_added,
    }


@pytest.mark.parametrize("chunk_rows", [2000, 1])
def test_successive_cost_states_are_one_net_change(tree, db, chunk_rows):
    write_transcript(
        tree, "sess-a", assistant(msg="m1"), cost(9.67, 1), cost(21.73, 2), cost(58.81, 3)
    )
    ingest(tree, db, chunk_rows=chunk_rows)
    assert q(db, "SELECT cost_usd, lines_added FROM sessions") == [(58.81, 3)]
    for _ in range(2):
        assert ingest(tree, db, full=True, chunk_rows=chunk_rows).rows_written == 0
    assert q(db, "SELECT cost_usd, lines_added FROM sessions") == [(58.81, 3)]


def test_a_cost_that_really_grew_is_counted_once(tree, db):
    path = write_transcript(tree, "sess-a", assistant(msg="m1"), cost(9.67, 1), cost(21.73, 2))
    ingest(tree, db)
    with path.open("a") as f:
        f.write(json.dumps(cost(30.0, 3)) + "\n")
        f.write(json.dumps(cost(40.0, 4)) + "\n")
    assert ingest(tree, db).rows_written == 1
