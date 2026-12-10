"""Incremental, idempotent, read-only ingest of the transcript tree into the v2 tables."""

import builtins
import fcntl
import hashlib
import io
import json
import os
import shutil
import sqlite3
import threading

import pytest
from synthetic import (
    SECRET,
    assistant,
    lines,
    system,
    tool_result,
    tool_use,
    user,
    write_subagent,
    write_transcript,
)

from claude_growthbook_watcher.ingest import (
    IngestAlreadyRunning,
    ProjectsDirNotFound,
    run_ingest,
)
from claude_growthbook_watcher.store import Store

# ADR reading: run_ingest(projects_dir, db_path, *, full=False, chunk_rows=2000) -> IngestStats
# takes the flock on `<db>.ingest.lock`, opens its own Store, and raises IngestAlreadyRunning when
# the lock is held. IngestStats has int fields files_seen, files_opened, rows_written and
# skipped_records (records of a wanted type that were unparseable or lacked a required key).
# ADR reading: the file's own session id (for cost-state / derived-from / project) is the stem of
# a top-level `<project>/<session>.jsonl`; subagent and workflow files have none.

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


def session_one(tree):
    return write_transcript(
        tree,
        "sess-a",
        assistant(msg="m1", ts=T.format(0)),
        assistant(msg="m2", ts=T.format(1), block=tool_use("t1", "Bash")),
        tool_result("t1", is_error=True, ts=T.format(2)),
        user("hello", ts=T.format(3), uuid="p1"),
    )


class TestFirstRun:
    def test_ingests_all_fact_kinds(self, tree, db):
        session_one(tree)
        stats = ingest(tree, db)
        assert stats.files_seen == 1 and stats.files_opened == 1
        assert [r["message_id"] for r in q(db, "SELECT message_id FROM requests ORDER BY 1")] == [
            "m1",
            "m2",
        ]
        assert q(db, "SELECT tool_use_id, name FROM tool_calls") == [
            {"tool_use_id": "t1", "name": "Bash"}
        ]
        assert q(db, "SELECT tool_use_id, is_error FROM tool_results") == [
            {"tool_use_id": "t1", "is_error": 1}
        ]
        assert q(db, "SELECT uuid, kind FROM marks") == [{"uuid": "p1", "kind": "prompt"}]
        assert stats.rows_written == 2 + 1 + 1 + 1 + 1  # +1 for the sessions row

    def test_project_is_the_directory_of_the_file_named_after_the_session(self, tree, db):
        session_one(tree)
        ingest(tree, db)
        assert q(db, "SELECT project FROM sessions WHERE session_id='sess-a'") == [
            {"project": "-home-user-proj"}
        ]

    def test_subagent_file_counts_under_the_parent_session_with_agent_id(self, tree, db):
        write_subagent(
            tree,
            "sess-a",
            "ag1",
            assistant(msg="sub1", agent="ag1", ts=T.format(5)),
            user("sub prompt", isSidechain=True, agentId="ag1"),
        )
        ingest(tree, db)
        assert q(db, "SELECT session_id, agent_id FROM requests") == [
            {"session_id": "sess-a", "agent_id": "ag1"}
        ]
        assert q(db, "SELECT * FROM marks") == []
        # A subagent file is not named after the session, so it does not set the project.
        assert all(r["project"] is None for r in q(db, "SELECT project FROM sessions"))

    def test_nested_workflow_files_are_walked(self, tree, db):
        path = tree / "projects" / "-home-user-proj" / "sess-a" / "subagents" / "workflows" / "wf1"
        path.mkdir(parents=True)
        (path / "agent-x.jsonl").write_text(lines(assistant(msg="wf-m", agent="x")))
        (path / "journal.jsonl").write_text('{"type":"journal","step":1}\n')
        ingest(tree, db)
        assert [r["message_id"] for r in q(db, "SELECT message_id FROM requests")] == ["wf-m"]

    def test_non_jsonl_files_are_ignored(self, tree, db):
        session_one(tree)
        (tree / "projects" / "-home-user-proj" / "notes.txt").write_text("m1")
        assert ingest(tree, db).files_seen == 1

    def test_cost_state_and_derived_from_fill_the_session_row(self, tree, db):
        write_transcript(
            tree,
            "sess-a",
            {"type": "derived-from", "sessions": [{"id": "sess-0", "via": "compact"}]},
            assistant(msg="m1"),
            {"type": "cost-state", "sessionId": "sess-a", "totalCostUSD": 1.0},
            {"type": "cost-state", "sessionId": "sess-a", "totalCostUSD": 2.5},
            {"type": "cost-state", "sessionId": "sess-copied", "totalCostUSD": 99.0},
        )
        ingest(tree, db)
        sess = q(db, "SELECT * FROM sessions WHERE session_id='sess-a'")[0]
        assert sess["cost_usd"] == 2.5
        assert (sess["derived_from"], sess["derived_via"]) == ("sess-0", "compact")
        assert q(db, "SELECT * FROM sessions WHERE session_id='sess-copied'") == []


class TestResponseSplitAcrossRecords:
    def test_one_message_over_many_records_is_one_request(self, tree, db):
        write_transcript(
            tree,
            "sess-a",
            assistant(msg="m1", ts=T.format(0)),
            assistant(msg="m1", ts=T.format(1), block=tool_use("t1")),
            assistant(msg="m1", ts=T.format(2), block=tool_use("t2")),
        )
        ingest(tree, db)
        (row,) = q(db, "SELECT ts, output_tokens FROM requests")
        assert row["output_tokens"] == 20  # not 60: usage is not summed per record
        assert row["ts"] == "2026-12-10T10:00:00.000000+00:00"  # earliest block record
        assert len(q(db, "SELECT * FROM tool_calls")) == 2


class TestDuplicatedHistory:
    def build(self, tree, original_session, copy_session):
        write_transcript(
            tree,
            original_session,
            assistant(msg="m1", session=original_session, ts=T.format(0)),
            assistant(msg="m2", session=original_session, ts=T.format(1)),
        )
        write_transcript(
            tree,
            copy_session,
            # Copied history re-stamped later, one relabelled with the successor's sessionId.
            assistant(msg="m1", session=original_session, ts=T.format(30)),
            assistant(msg="m2", session=copy_session, ts=T.format(31)),
            assistant(msg="m3", session=copy_session, ts=T.format(40)),
        )

    def dump(self, db):
        return q(db, "SELECT message_id, session_id, ts FROM requests ORDER BY message_id")

    def test_earliest_copy_wins_and_counts_once(self, tree, db):
        self.build(tree, "sess-a", "sess-b")
        ingest(tree, db)
        got = self.dump(db)
        assert [(r["message_id"], r["session_id"]) for r in got] == [
            ("m1", "sess-a"),
            ("m2", "sess-a"),
            ("m3", "sess-b"),
        ]

    @pytest.mark.parametrize("first", ["sess-a", "sess-b"])
    def test_result_does_not_depend_on_which_file_is_ingested_first(
        self, tree, db, tmp_path, first
    ):
        self.build(tree, "sess-a", "sess-b")
        ingest(tree, tmp_path / "all-at-once.db")
        second = "sess-b" if first == "sess-a" else "sess-a"
        held = tree / "projects" / "-home-user-proj" / f"{second}.jsonl"
        stash = held.rename(tmp_path / "stash.jsonl")
        ingest(tree, db)  # only `first` exists
        stash.rename(held)
        ingest(tree, db)
        assert self.dump(db) == self.dump(tmp_path / "all-at-once.db")

    def test_a_record_is_owned_by_its_own_session_id_not_the_files(self, tree, db):
        write_transcript(tree, "sess-b", assistant(msg="m1", session="sess-other"))
        ingest(tree, db)
        assert q(db, "SELECT session_id FROM requests") == [{"session_id": "sess-other"}]

    def test_timestamp_forms_compare_correctly_across_copies(self, tree, db):
        # Z form and +00:00 form of times 0.5 s apart: the earlier one must win, which a raw
        # string compare of 'Z' against '+00:00' would get wrong around the fraction dot.
        write_transcript(
            tree, "sess-b", assistant(msg="m1", session="sess-b", ts="2026-12-10T10:00:00.500Z")
        )
        write_transcript(
            tree,
            "sess-c",
            assistant(msg="m1", session="sess-c", ts="2026-12-10T10:00:00+00:00"),
        )
        ingest(tree, db)
        assert q(db, "SELECT session_id FROM requests") == [{"session_id": "sess-c"}]


class TestIncremental:
    def test_second_run_writes_nothing_and_opens_nothing(self, tree, db, monkeypatch):
        session_one(tree)
        ingest(tree, db)
        opened = spy_opens(monkeypatch)
        stats = ingest(tree, db)
        assert stats.rows_written == 0
        assert stats.files_opened == 0
        assert [p for p in opened if p.endswith(".jsonl")] == []

    def test_offset_is_the_byte_after_the_last_newline(self, tree, db):
        path = session_one(tree)
        ingest(tree, db)
        (row,) = q(db, "SELECT path, size, offset FROM transcript_files")
        assert row["path"] == str(path)
        assert row["offset"] == row["size"] == path.stat().st_size

    def test_appended_records_are_read_from_the_old_offset_only(self, tree, db):
        path = session_one(tree)
        ingest(tree, db)
        before = q(db, "SELECT offset FROM transcript_files")[0]["offset"]
        with path.open("a") as fh:
            fh.write(lines(assistant(msg="m3", ts=T.format(9))))
        stats = ingest(tree, db)
        assert stats.rows_written == 1 and stats.files_opened == 1
        assert q(db, "SELECT offset FROM transcript_files")[0]["offset"] > before
        assert len(q(db, "SELECT * FROM requests")) == 3

    def test_half_written_final_line_is_left_for_the_next_run(self, tree, db):
        path = write_transcript(tree, "sess-a", assistant(msg="m1"))
        full = lines(assistant(msg="m2", ts=T.format(5))).rstrip("\n")
        with path.open("a") as fh:
            fh.write(full)  # no trailing newline: Claude Code is mid-write
        stats = ingest(tree, db)
        assert [r["message_id"] for r in q(db, "SELECT message_id FROM requests")] == ["m1"]
        assert stats.skipped_records == 0  # a partial line is not a malformed one
        offset = q(db, "SELECT offset FROM transcript_files")[0]["offset"]
        assert 0 < offset < path.stat().st_size
        assert offset == len(lines(assistant(msg="m1", uuid="x")).encode()) or offset > 0
        with path.open("a") as fh:
            fh.write("\n")
        ingest(tree, db)
        assert sorted(r["message_id"] for r in q(db, "SELECT message_id FROM requests")) == [
            "m1",
            "m2",
        ]
        assert q(db, "SELECT offset FROM transcript_files")[0]["offset"] == path.stat().st_size

    def test_a_file_with_only_a_partial_line_keeps_offset_zero(self, tree, db):
        path = tree / "projects" / "-home-user-proj" / "sess-a.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(assistant(msg="m1")))  # no newline at all
        ingest(tree, db)
        assert q(db, "SELECT * FROM requests") == []
        assert q(db, "SELECT offset FROM transcript_files") == [{"offset": 0}]

    def test_empty_file_is_fine(self, tree, db):
        path = tree / "projects" / "-home-user-proj" / "sess-a.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text("")
        assert ingest(tree, db).rows_written == 0

    def test_replaced_file_is_reread_from_zero(self, tree, db):
        path = session_one(tree)
        ingest(tree, db)
        new = path.with_suffix(".new")
        new.write_text(lines(assistant(msg="m9", ts=T.format(20))) + lines(assistant(msg="m1")))
        os.replace(new, path)  # new inode
        ingest(tree, db)
        assert "m9" in [r["message_id"] for r in q(db, "SELECT message_id FROM requests")]
        assert len(q(db, "SELECT * FROM requests WHERE message_id='m1'")) == 1

    def test_larger_replacement_with_a_new_inode_is_reread_from_zero(self, tree, db):
        # The size < offset guard alone cannot catch this: only the inode tells the files apart.
        path = session_one(tree)
        ingest(tree, db)
        old_offset = q(db, "SELECT offset FROM transcript_files")[0]["offset"]
        new = path.with_suffix(".new")
        new.write_text(
            lines(assistant(msg="m9", ts=T.format(20)))
            + lines(*[assistant(msg=f"pad{i}", ts=T.format(21)) for i in range(10)])
        )
        os.replace(new, path)  # write-to-temp + rename: a new inode
        assert path.stat().st_size > old_offset
        ingest(tree, db)
        ids = [r["message_id"] for r in q(db, "SELECT message_id FROM requests")]
        assert "m9" in ids and "pad9" in ids

    def test_a_file_that_reappears_unchanged_is_no_longer_missing(self, tree, db):
        path = session_one(tree)
        ingest(tree, db)
        stash = path.rename(path.with_suffix(".away"))
        ingest(tree, db)
        assert q(db, "SELECT missing_since IS NOT NULL AS gone FROM transcript_files") == [
            {"gone": 1}
        ]
        stash.rename(path)  # same inode, size and mtime
        stats = ingest(tree, db)
        assert q(db, "SELECT missing_since FROM transcript_files") == [{"missing_since": None}]
        assert stats.rows_written == 0

    def test_shrunk_file_resets_the_offset(self, tree, db):
        path = session_one(tree)
        ingest(tree, db)
        with path.open("r+") as fh:  # same inode, smaller
            fh.write(lines(assistant(msg="m7", ts=T.format(30))))
            fh.truncate()
        assert path.stat().st_size < q(db, "SELECT offset FROM transcript_files")[0]["offset"]
        ingest(tree, db)
        assert "m7" in [r["message_id"] for r in q(db, "SELECT message_id FROM requests")]
        assert q(db, "SELECT offset FROM transcript_files")[0]["offset"] == path.stat().st_size

    def test_full_rereads_everything_but_writes_no_new_rows(self, tree, db):
        session_one(tree)
        ingest(tree, db)
        stats = ingest(tree, db, full=True)
        assert stats.files_opened == 1
        assert stats.rows_written == 0

    def test_deleted_file_is_marked_missing_and_its_facts_are_kept(self, tree, db):
        path = session_one(tree)
        ingest(tree, db)
        path.unlink()
        ingest(tree, db)
        assert q(db, "SELECT missing_since IS NOT NULL AS gone FROM transcript_files") == [
            {"gone": 1}
        ]
        assert len(q(db, "SELECT * FROM requests")) == 2

    def test_unchanged_size_and_mtime_skips_without_opening(self, tree, db, monkeypatch):
        path = session_one(tree)
        ingest(tree, db)
        opened = spy_opens(monkeypatch)
        os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns))  # no change
        ingest(tree, db)
        assert not [p for p in opened if p.endswith("sess-a.jsonl")]


class TestProjectsDir:
    def test_missing_directory_raises_and_creates_nothing(self, tree, db):
        with pytest.raises(ProjectsDirNotFound):
            ingest(tree, db)
        assert not db.exists()

    def test_a_vanished_tree_does_not_mark_known_files_missing(self, tree, db):
        session_one(tree)
        ingest(tree, db)
        shutil.rmtree(tree / "projects")
        with pytest.raises(ProjectsDirNotFound):
            ingest(tree, db)
        assert q(db, "SELECT missing_since FROM transcript_files") == [{"missing_since": None}]

    def test_a_file_where_the_directory_should_be_raises(self, tree, db):
        tree.mkdir()
        (tree / "projects").write_text("not a directory")
        with pytest.raises(ProjectsDirNotFound):
            ingest(tree, db)

    def test_an_unlistable_directory_raises(self, tree, db):
        session_one(tree)
        (tree / "projects").chmod(0)
        try:
            if os.access(tree / "projects", os.R_OK):
                pytest.skip("permissions are not enforced for this user")
            with pytest.raises(ProjectsDirNotFound):
                ingest(tree, db)
        finally:
            (tree / "projects").chmod(0o755)


class TestTiesAndMoves:
    """Same key, same ts, different session: the smaller session id wins, in either order."""

    def tied_pair(self, tree):
        for sid, err in (("sess-a", True), ("sess-b", False)):
            write_transcript(
                tree,
                sid,
                assistant(msg="m1", session=sid, ts=T.format(0), uuid="same-u"),
                assistant(
                    msg=f"call-{sid}",
                    session=sid,
                    ts=T.format(1),
                    block=tool_use("t1", "Bash"),
                ),
                tool_result("t1", is_error=err, session=sid, ts=T.format(2)),
                user("hi", session=sid, ts=T.format(3), uuid="p1"),
            )

    def dump(self, db):
        return {
            "requests": q(db, "SELECT message_id, session_id, ts FROM requests ORDER BY 1"),
            "tool_calls": q(db, "SELECT tool_use_id, session_id, message_id FROM tool_calls"),
            "tool_results": q(db, "SELECT * FROM tool_results"),
            "marks": q(db, "SELECT uuid, session_id FROM marks"),
        }

    def run_in_order(self, tree, db, tmp_path, first):
        self.tied_pair(tree)
        second = "sess-b" if first == "sess-a" else "sess-a"
        held = tree / "projects" / "-home-user-proj" / f"{second}.jsonl"
        stash = held.rename(tmp_path / "stash.jsonl")
        first_stats = ingest(tree, db)
        stash.rename(held)
        return first_stats, ingest(tree, db)

    @pytest.mark.parametrize("first", ["sess-a", "sess-b"])
    def test_stored_rows_do_not_depend_on_ingest_order(self, tree, db, tmp_path, first):
        self.run_in_order(tree, db, tmp_path, first)
        got = self.dump(db)
        assert got["requests"][0]["session_id"] == "sess-a"
        assert got["tool_calls"][0]["session_id"] == "sess-a"
        assert got["marks"] == [{"uuid": "p1", "session_id": "sess-a"}]
        # tool_results carry no session id; on equal ts the error outcome wins, whatever the order
        assert got["tool_results"][0]["is_error"] == 1

    def test_both_orders_store_identical_rows(self, tree, db, tmp_path):
        self.run_in_order(tree, db, tmp_path, "sess-a")
        a_first = self.dump(db)
        shutil.rmtree(tree)
        self.run_in_order(tree, tmp_path / "b.db", tmp_path, "sess-b")
        assert self.dump(tmp_path / "b.db") == a_first

    def test_ties_are_counted_when_the_smaller_session_arrives_first(self, tree, db, tmp_path):
        _, second = self.run_in_order(tree, db, tmp_path, "sess-a")
        assert second.ties == 4  # request m1, tool_call t1, tool_result t1, mark p1
        assert second.moved == 0

    def test_a_tie_won_by_the_later_arrival_is_a_move(self, tree, db, tmp_path):
        _, second = self.run_in_order(tree, db, tmp_path, "sess-b")
        assert second.ties == 4
        assert second.moved == 3  # tool_results have no session id to move

    def test_an_earlier_copy_arriving_later_is_a_move_not_a_tie(self, tree, db):
        write_transcript(tree, "sess-b", assistant(msg="m1", session="sess-b", ts=T.format(30)))
        first = ingest(tree, db)
        write_transcript(tree, "sess-a", assistant(msg="m1", session="sess-a", ts=T.format(0)))
        second = ingest(tree, db)
        assert (first.ties, first.moved) == (0, 0)
        assert (second.ties, second.moved) == (0, 1)
        assert q(db, "SELECT session_id FROM requests") == [{"session_id": "sess-a"}]

    def test_distinct_sessions_with_distinct_ts_are_neither(self, tree, db):
        write_transcript(tree, "sess-a", assistant(msg="m1", session="sess-a", ts=T.format(0)))
        write_transcript(tree, "sess-b", assistant(msg="m1", session="sess-b", ts=T.format(5)))
        stats = ingest(tree, db)
        assert (stats.ties, stats.moved) == (0, 0)


class TestSessionColumns:
    def test_durations_and_entrypoint_reach_the_sessions_row(self, tree, db):
        write_transcript(
            tree,
            "sess-a",
            assistant(msg="m1", entrypoint="cli"),
            {
                "type": "cost-state",
                "sessionId": "sess-a",
                "totalAPIDuration": 4000,
                "totalToolDuration": 250,
            },
        )
        ingest(tree, db)
        assert q(db, "SELECT entrypoint, api_duration_ms, tool_duration_ms FROM sessions") == [
            {"entrypoint": "cli", "api_duration_ms": 4000, "tool_duration_ms": 250}
        ]

    def test_first_entrypoint_wins_within_a_file_and_across_runs(self, tree, db):
        path = write_transcript(
            tree,
            "sess-a",
            assistant(msg="m1", entrypoint="cli"),
            assistant(msg="m2", entrypoint="sdk-cli", ts=T.format(1)),
        )
        ingest(tree, db)
        with path.open("a") as fh:
            fh.write(lines(assistant(msg="m3", entrypoint="vscode", ts=T.format(2))))
        ingest(tree, db)
        assert q(db, "SELECT entrypoint FROM sessions") == [{"entrypoint": "cli"}]


class TestChunking:
    def many(self, tree, n):
        return write_transcript(
            tree, "sess-a", *[assistant(msg=f"m{i}", ts=T.format(i % 60)) for i in range(n)]
        )

    def test_small_chunks_give_the_same_result(self, tree, db, tmp_path):
        self.many(tree, 25)
        ingest(tree, db, chunk_rows=4)
        ingest(tree, tmp_path / "big.db")
        assert q(db, "SELECT * FROM requests ORDER BY message_id") == q(
            tmp_path / "big.db", "SELECT * FROM requests ORDER BY message_id"
        )

    def test_a_crash_between_chunks_never_advances_offset_past_written_facts(
        self, tree, db, monkeypatch
    ):
        path = self.many(tree, 10)
        real = Store.write_facts
        calls = {"n": 0}

        def flaky(self, facts, file_state=None):
            calls["n"] += 1
            if calls["n"] == 3:
                raise RuntimeError("killed")
            return real(self, facts, file_state)

        monkeypatch.setattr(Store, "write_facts", flaky)
        with pytest.raises(RuntimeError, match="killed"):
            ingest(tree, db, chunk_rows=2)
        monkeypatch.setattr(Store, "write_facts", real)
        done = len(q(db, "SELECT * FROM requests"))
        assert 0 < done < 10
        ingest(tree, db, chunk_rows=2)
        assert len(q(db, "SELECT * FROM requests")) == 10
        assert q(db, "SELECT offset FROM transcript_files")[0]["offset"] == path.stat().st_size

    def test_no_chunk_exceeds_the_row_limit(self, tree, db, monkeypatch):
        self.many(tree, 13)
        sizes = []
        real = Store.write_facts

        def watch(self, facts, file_state=None):
            sizes.append(
                len(facts.requests)
                + len(facts.tool_calls)
                + len(facts.tool_results)
                + len(facts.marks)
                + len(facts.sessions)
            )
            return real(self, facts, file_state)

        monkeypatch.setattr(Store, "write_facts", watch)
        ingest(tree, db, chunk_rows=5)
        assert len(sizes) >= 3 and max(sizes) <= 5

    def test_a_writer_holding_the_database_lock_is_waited_for(self, tree, db):
        session_one(tree)
        ingest(tree, db)
        with open(tree / "projects" / "-home-user-proj" / "sess-a.jsonl", "a") as fh:
            fh.write(lines(assistant(msg="m5", ts=T.format(50))))
        holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
        holder.execute("BEGIN IMMEDIATE")

        def release() -> None:
            holder.execute("ROLLBACK")
            holder.close()

        timer = threading.Timer(0.5, release)
        timer.start()
        try:
            ingest(tree, db)  # blocks on the busy timeout, then commits
        finally:
            timer.join()
        assert "m5" in [r["message_id"] for r in q(db, "SELECT message_id FROM requests")]


class TestLock:
    def test_second_concurrent_ingest_exits_at_once(self, tree, db):
        session_one(tree)
        lock = open(str(db) + ".ingest.lock", "w")  # noqa: SIM115
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with pytest.raises(IngestAlreadyRunning):
                ingest(tree, db)
            assert not db.exists() or q(db, "SELECT * FROM requests") == []
        finally:
            lock.close()
        assert ingest(tree, db).rows_written > 0

    def test_lock_is_released_after_a_failure(self, tree, db, monkeypatch):
        session_one(tree)

        def boom(self, facts, file_state=None):
            raise RuntimeError("boom")

        monkeypatch.setattr(Store, "write_facts", boom)
        with pytest.raises(RuntimeError):
            ingest(tree, db)
        monkeypatch.undo()
        assert ingest(tree, db).rows_written > 0


class TestTurnsAndMarks:
    def test_turn_classification_end_to_end(self, tree, db):
        write_transcript(
            tree,
            "sess-a",
            user("human", uuid="u-human", ts=T.format(1)),
            user("note", uuid="u-note", ts=T.format(2), origin={"kind": "task-notification"}),
            user("meta", uuid="u-meta", ts=T.format(3), isMeta=True),
            user("summary", uuid="u-sum", ts=T.format(4), isCompactSummary=True),
            user(
                "<command-name>/effort</command-name><command-args>max</command-args>",
                uuid="u-cmd",
                ts=T.format(5),
            ),
            user("side", uuid="u-side", ts=T.format(6), isSidechain=True, agentId="ag1"),
            tool_result("t1", uuid="u-res", ts=T.format(7)),
            system(
                "compact_boundary",
                ts=T.format(8),
                compactMetadata={
                    "trigger": "manual",
                    "preTokens": 1,
                    "postTokens": 2,
                    "durationMs": 3,
                },
            ),
            system(
                "api_error", ts=T.format(9), retryAttempt=1, maxRetries=3, error={"status": 529}
            ),
            system("model_refusal_fallback", ts=T.format(10)),
            system("turn_duration", ts=T.format(11), durationMs=10, messageCount=2),
            assistant(
                msg="e1",
                model="<synthetic>",
                ts=T.format(12),
                isApiErrorMessage=True,
                apiErrorStatus=429,
                apiErrorType="rate_limit_error",
            ),
            assistant(msg="r1", ts=T.format(13), stop_reason="refusal"),
        )
        ingest(tree, db)
        kinds = {r["uuid"]: r["kind"] for r in q(db, "SELECT uuid, kind FROM marks")}
        by_kind = sorted(kinds.values())
        assert by_kind == sorted(
            [
                "prompt",
                "notification",
                "command",
                "compaction",
                "api_retry",
                "refusal_fallback",
                "turn_end",
                "api_error",
            ]
        )
        assert kinds["u-human"] == "prompt" and kinds["u-note"] == "notification"
        assert q(db, "SELECT message_id FROM requests") == [{"message_id": "r1"}]  # not <synthetic>
        assert q(db, "SELECT stop_reason FROM requests") == [{"stop_reason": "refusal"}]


class TestRobustness:
    def test_malformed_and_unknown_lines_do_not_abort_the_file(self, tree, db):
        path = tree / "projects" / "-home-user-proj" / "sess-a.jsonl"
        path.parent.mkdir(parents=True)
        bad_assistant = '{"type":"assistant","message":{"id":'  # truncated JSON, wanted type
        path.write_text(
            "not json at all\n"
            + bad_assistant
            + "\n"
            + lines({"type": "brand-new-type", "x": 1}, {"type": "mode"})
            + "\n"  # blank line
            + lines(assistant(msg="m1"))
            + json.dumps(assistant(msg="nokey", ts=T.format(1)) | {"timestamp": None})
            + "\n"
        )
        stats = ingest(tree, db)
        assert [r["message_id"] for r in q(db, "SELECT message_id FROM requests")] == ["m1"]
        assert stats.skipped_records == 2  # the truncated wanted-type line, the missing timestamp
        assert q(db, "SELECT offset FROM transcript_files")[0]["offset"] == path.stat().st_size

    def test_binary_garbage_line_is_skipped(self, tree, db):
        path = tree / "projects" / "-home-user-proj" / "sess-a.jsonl"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"\xff\xfe\x00garbage\n" + lines(assistant(msg="m1")).encode())
        ingest(tree, db)
        assert len(q(db, "SELECT * FROM requests")) == 1

    def test_a_multi_megabyte_line_is_handled_and_not_stored(self, tree, db):
        huge = {"type": "tool_use", "id": "t1", "name": "Write", "input": {"c": "x" * 3_000_000}}
        write_transcript(tree, "sess-a", assistant(msg="m1", block=huge), assistant(msg="m2"))
        ingest(tree, db)
        assert len(q(db, "SELECT * FROM requests")) == 2
        assert os.path.getsize(db) < 1_000_000

    def test_many_files_in_one_run(self, tree, db):
        for i in range(40):
            write_transcript(tree, f"sess-{i:02d}", assistant(msg=f"m{i}", session=f"sess-{i:02d}"))
        assert ingest(tree, db).files_opened == 40
        assert len(q(db, "SELECT * FROM requests")) == 40


class TestPrivacy:
    def test_no_planted_text_reaches_the_database(self, tree, db):
        write_transcript(
            tree,
            "sess-a",
            assistant(msg="m1", block=tool_use("t1", "Bash"), customTitle=SECRET),
            assistant(msg="m2", thinking=SECRET, aiTitle=SECRET, lastPrompt=SECRET),
            tool_result("t1", is_error=True, ts=T.format(2)),
            user(SECRET, uuid="p1"),
            user(
                f"<command-name>/model</command-name><command-args>{SECRET}</command-args>",
                uuid="p2",
            ),
            system("api_error", retryAttempt=1, maxRetries=2, error={"status": 529, "m": SECRET}),
            system("compact_boundary", compactMetadata={"trigger": "auto", "summary": SECRET}),
            {"type": "last-prompt", "lastPrompt": SECRET},
            {"type": "pr-link", "url": f"https://example.invalid/{SECRET}"},
            {"type": "file-history-snapshot", "snapshot": {"f": SECRET}},
            {"type": "api-request-blob", "blob": SECRET},
        )
        ingest(tree, db)
        conn = sqlite3.connect(db)
        dump = "\n".join(conn.iterdump())
        conn.close()
        assert SECRET not in dump
        assert "/home/user" not in dump.replace("-home-user-proj", "")  # cwd never stored

    # The allow-lists only matter for text that fails them, so plant text with spaces and
    # punctuation in each field the parser does read (a hyphenated token would pass an enum check).
    FREE = f"{SECRET} with spaces; and punctuation!"

    @pytest.mark.parametrize(
        "record",
        [
            assistant(msg="m1", stop_reason=FREE),
            assistant(msg="m1", effort=FREE),
            assistant(msg="m1", perTurnEffort=FREE),
            assistant(msg="m1", entrypoint=FREE),
            assistant(msg="m1", model="<synthetic>", isApiErrorMessage=True, apiErrorType=FREE),
            system("compact_boundary", compactMetadata={"trigger": FREE, "preTokens": 1}),
            {
                "type": "derived-from",
                "sessions": [{"id": "sess-parent", "via": FREE}],
            },
            user(f"<command-name>/model {FREE}</command-name>"),
            user(f"<command-name>{FREE}</command-name>"),
            assistant(msg="m" + "x" * 300 + FREE),
            assistant(msg="m1", uuid="u" * 300 + FREE, requestRef=FREE + "r" * 300),
            assistant(msg="m1", block=tool_use("t" * 300 + FREE, "Read")),
            assistant(msg="m1", block=tool_use("t1", "n" * 300 + FREE)),
        ],
        ids=[
            "stop_reason",
            "effort",
            "perTurnEffort",
            "entrypoint",
            "apiErrorType",
            "compact-trigger",
            "derived-via",
            "command-name-with-args",
            "command-name-free-text",
            "long-message-id",
            "long-uuid-and-ref",
            "long-tool-use-id",
            "long-tool-name",
        ],
    )
    def test_free_text_in_a_field_the_parser_reads_is_not_stored(self, tree, db, record):
        write_transcript(tree, "sess-a", record)
        ingest(tree, db)
        conn = sqlite3.connect(db)
        dump = "\n".join(conn.iterdump())
        conn.close()
        assert SECRET not in dump

    def test_command_name_is_kept_but_not_its_arguments(self, tree, db):
        write_transcript(
            tree,
            "sess-a",
            user(
                f"<command-name>/model</command-name><command-args>{SECRET}</command-args>",
                uuid="p2",
            ),
        )
        ingest(tree, db)
        (row,) = q(db, "SELECT kind, data_json FROM marks")
        assert row["kind"] == "command" and "/model" in row["data_json"]


class TestReadOnlyTowardSources:
    def test_transcripts_are_never_opened_for_writing(self, tree, db, monkeypatch):
        session_one(tree)
        write_subagent(tree, "sess-a", "ag1", assistant(msg="s1", agent="ag1"))
        modes = []
        real_open, real_os_open = io.open, os.open

        def spy_open(file, mode="r", *a, **kw):
            if str(file).endswith(".jsonl"):
                modes.append(mode)
            return real_open(file, mode, *a, **kw)

        def spy_os_open(path, flags, *a, **kw):
            if str(path).endswith(".jsonl"):
                modes.append(flags)
            return real_os_open(path, flags, *a, **kw)

        monkeypatch.setattr(io, "open", spy_open)
        monkeypatch.setattr(builtins, "open", spy_open)
        monkeypatch.setattr(os, "open", spy_os_open)
        ingest(tree, db)
        ingest(tree, db, full=True)
        assert modes, "the spy saw no transcript open; the test is not exercising anything"
        for mode in modes:
            if isinstance(mode, str):
                assert not set(mode) & set("wa+x"), mode
            else:
                assert mode & (os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT) == 0

    def test_content_mtime_and_size_are_untouched(self, tree, db):
        paths = [
            session_one(tree),
            write_subagent(tree, "sess-a", "ag1", assistant(msg="s1", agent="ag1")),
        ]
        before = [(p.stat().st_mtime_ns, p.stat().st_size, sha(p)) for p in paths]
        ingest(tree, db)
        ingest(tree, db, full=True)
        assert [(p.stat().st_mtime_ns, p.stat().st_size, sha(p)) for p in paths] == before


def sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def spy_opens(monkeypatch) -> list[str]:
    opened: list[str] = []
    real_open, real_os_open = io.open, os.open

    def spy(file, *a, **kw):
        opened.append(str(file))
        return real_open(file, *a, **kw)

    def spy_os(path, *a, **kw):
        opened.append(str(path))
        return real_os_open(path, *a, **kw)

    monkeypatch.setattr(io, "open", spy)
    monkeypatch.setattr(builtins, "open", spy)
    monkeypatch.setattr(os, "open", spy_os)
    return opened
