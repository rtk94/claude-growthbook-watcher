"""Stage C: ``api-request`` records -> ``request_configs`` rows (schema v4)."""

import json
import sqlite3

import pytest
from synthetic import SECRET, api_request, assistant, write_subagent, write_transcript

from claude_growthbook_watcher.ingest import run_ingest
from claude_growthbook_watcher.records import Facts, facts_from_record
from claude_growthbook_watcher.store import _V1, _V2, _V3, SCHEMA_VERSION, Store

# ADR reading: facts_from_record(api_request(...)).request_configs is a list of dicts keyed by the
# `request_configs` column names; a record lacking id, a zone-aware timestamp or sessionId is
# counted in `skipped` and yields no row. `betas_json` is a JSON list, sorted. `context_edits_json`
# is a JSON list of the edit *types* (the `keep` value is never stored). Unknown or malformed enum
# strings become None (the row is still written), like effort elsewhere in records.py.
# ADR reading: the store takes the rows through `Facts(request_configs=[...])` in `write_facts`.

FREE = f"{SECRET} with spaces; and punctuation!"
COLUMNS = (
    "request_ref", "ts", "session_id", "model", "max_tokens", "effort", "thinking_type",
    "thinking_display", "thinking_budget", "betas_json", "context_edits_json", "safeguards_count",
    "config_hash",
)  # fmt: skip


def one(record: dict) -> dict:
    (row,) = facts_from_record(record).request_configs
    return row


def q(db, sql):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql)]
    finally:
        conn.close()


class TestParsing:
    def test_a_real_shaped_record_becomes_one_row(self):
        row = one(api_request(safeguards=None))
        assert row["request_ref"] == "req-0000000000000000000000000000001"
        assert row["session_id"] == "sess-a"
        assert row["ts"].startswith("2026-12-10T10:00:00")
        assert row["model"] == "model-x"
        assert row["max_tokens"] == 64000
        assert row["effort"] == "high"
        assert (row["thinking_type"], row["thinking_display"]) == ("adaptive", "summarized")
        assert json.loads(row["betas_json"]) == ["beta-a", "beta-b", "beta-c"]
        assert json.loads(row["context_edits_json"]) == ["clear_thinking_20251015"]
        assert row["config_hash"]

    def test_the_row_has_exactly_the_documented_columns(self):
        assert set(one(api_request())) == set(COLUMNS)

    def test_betas_are_stored_sorted(self):
        row = one(api_request(betas=("zeta", "alpha", "mid")))
        assert json.loads(row["betas_json"]) == ["alpha", "mid", "zeta"]

    @pytest.mark.parametrize("display", ["updates", "summarized", "omitted"])
    def test_every_thinking_display_value_is_kept(self, display):
        row = one(api_request(thinking={"type": "adaptive", "display": display}))
        assert row["thinking_display"] == display

    @pytest.mark.parametrize("effort", ["high", "medium", "xhigh"])
    def test_every_effort_value_is_kept(self, effort):
        assert one(api_request(effort=effort))["effort"] == effort

    @pytest.mark.parametrize("tokens", [128000, 64000, 8192])
    def test_max_tokens_is_kept(self, tokens):
        assert one(api_request(max_tokens=tokens))["max_tokens"] == tokens

    def test_safeguards_are_stored_as_a_count_only(self):
        row = one(api_request(safeguards=[SECRET, {"rule": SECRET}, 3]))
        assert row["safeguards_count"] == 3
        assert SECRET not in json.dumps(row)

    def test_an_empty_safeguards_list_counts_zero(self):
        assert one(api_request(safeguards=[]))["safeguards_count"] == 0

    def test_a_missing_id_session_or_time_is_skipped_not_guessed(self):
        for key in ("id", "sessionId", "timestamp"):
            record = api_request()
            del record[key]
            facts = facts_from_record(record)
            assert facts.request_configs == [] and facts.skipped == 1, key

    def test_a_naive_timestamp_is_skipped(self):
        facts = facts_from_record(api_request(ts="2026-12-10T10:00:00"))
        assert facts.request_configs == [] and facts.skipped == 1

    def test_params_that_are_not_an_object_do_not_raise(self):
        for bad in (None, "x", [], 5):
            record = api_request()
            record["params"] = bad
            assert isinstance(facts_from_record(record), Facts)

    def test_wrong_types_become_none_not_errors(self):
        row = one(api_request(max_tokens="lots", betas="not-a-list", thinking="x", effort=7))
        assert row["max_tokens"] is None
        assert row["effort"] is None
        assert row["thinking_type"] is None and row["thinking_display"] is None
        assert json.loads(row["betas_json"] or "[]") == []

    def test_a_bool_is_not_a_max_tokens(self):
        assert one(api_request(max_tokens=True))["max_tokens"] is None

    def test_other_record_types_yield_no_config(self):
        assert facts_from_record(assistant(msg="m1")).request_configs == []
        blob = {"type": "api-request-blob", "id": "r", "params": {"model": "x"}}
        assert facts_from_record(blob).request_configs == []


class TestThinkingBudget:
    def test_the_budget_is_kept(self):
        row = one(api_request(thinking={"type": "enabled", "budget_tokens": 8000}))
        assert row["thinking_budget"] == 8000

    def test_it_is_none_when_absent_or_not_a_number(self):
        assert one(api_request())["thinking_budget"] is None
        for bad in ("lots", True, None, 1.5):
            row = one(api_request(thinking={"type": "enabled", "budget_tokens": bad}))
            assert row["thinking_budget"] is None

    def test_the_budget_is_part_of_the_hash(self):
        a = one(api_request(thinking={"type": "enabled", "budget_tokens": 8000}))
        b = one(api_request(thinking={"type": "enabled", "budget_tokens": 16000}))
        c = one(api_request(thinking={"type": "enabled"}))
        assert len({a["config_hash"], b["config_hash"], c["config_hash"]}) == 3


class TestEnumValidation:
    def test_a_beta_with_spaces_is_dropped_and_the_others_kept(self):
        row = one(api_request(betas=("beta-a", FREE, "beta-b")))
        assert json.loads(row["betas_json"]) == ["beta-a", "beta-b"]
        assert SECRET not in json.dumps(row)

    def test_a_beta_over_the_length_cap_is_dropped(self):
        row = one(api_request(betas=("beta-a", "b" * 150, "x" * 43)))
        assert json.loads(row["betas_json"]) == ["beta-a", "x" * 43]

    def test_non_string_betas_are_dropped(self):
        row = one(api_request(betas=("beta-a", 5, None, {"x": 1}, ["y"])))
        assert json.loads(row["betas_json"]) == ["beta-a"]

    @pytest.mark.parametrize(
        ("field", "record"),
        [
            ("model", api_request(model=FREE)),
            ("effort", api_request(effort=FREE)),
            ("thinking_type", api_request(thinking={"type": FREE, "display": "omitted"})),
            ("thinking_display", api_request(thinking={"type": "adaptive", "display": FREE})),
        ],
    )
    def test_free_text_in_an_enum_field_is_not_stored(self, field, record):
        row = one(record)
        assert row[field] is None
        assert SECRET not in json.dumps(row)

    def test_a_context_edit_type_with_spaces_is_dropped(self):
        edits = [{"type": FREE, "keep": FREE}, {"type": "clear_thinking_20251015", "keep": "x y"}]
        row = one(api_request(edits=edits))
        assert json.loads(row["context_edits_json"]) == ["clear_thinking_20251015"]

    def test_huge_beta_lists_do_not_blow_up(self):
        row = one(api_request(betas=tuple(f"beta-{i:05d}" for i in range(5000))))
        assert len(json.loads(row["betas_json"])) <= 5000


class TestConfigHash:
    def test_beta_order_does_not_change_the_hash(self):
        a = one(api_request(betas=("b1", "b2", "b3")))
        b = one(api_request(betas=("b3", "b1", "b2")))
        assert a["config_hash"] == b["config_hash"]

    def test_ref_time_and_session_are_not_part_of_the_hash(self):
        a = one(api_request(ref="req-1", session="s1", ts="2026-12-10T10:00:00Z"))
        b = one(api_request(ref="req-2", session="s2", ts="2026-12-11T11:11:11Z"))
        assert a["config_hash"] == b["config_hash"]

    def test_the_hash_is_stable_across_calls(self):
        assert one(api_request())["config_hash"] == one(api_request())["config_hash"]

    @pytest.mark.parametrize(
        "other",
        [
            {"model": "model-y"},
            {"max_tokens": 8192},
            {"effort": "xhigh"},
            {"betas": ("beta-a", "beta-b")},
            {"betas": ("beta-a", "beta-b", "beta-c", "beta-d")},
            {"thinking": {"type": "adaptive", "display": "omitted"}},
        ],
    )
    def test_any_setting_that_differs_changes_the_hash(self, other):
        assert one(api_request())["config_hash"] != one(api_request(**other))["config_hash"]

    def test_a_dropped_beta_is_not_hashed_so_it_cannot_split_a_config(self):
        a = one(api_request(betas=("beta-a", "beta-b")))
        b = one(api_request(betas=("beta-a", FREE, "beta-b")))
        assert a["config_hash"] == b["config_hash"]


def facts_of(*rows: dict) -> Facts:
    return Facts(request_configs=list(rows))


def cfg(ref="r1", session="s1", ts="2026-12-10T10:00:00.000000+00:00", **kw):
    row = one(api_request(ref=ref, session=session, ts=ts.replace("+00:00", "Z"), **kw))
    return row


class TestOwnership:
    def test_a_row_is_written_and_a_rewrite_changes_nothing(self, tmp_path):
        with Store(tmp_path / "cgw.db") as store:
            assert store.write_facts(facts_of(cfg())) >= 1
            assert store.write_facts(facts_of(cfg())) == 0
            assert len(store.rows("SELECT * FROM request_configs")) == 1

    def test_the_earlier_copy_wins_in_either_order(self, tmp_path):
        early = cfg(session="s2", ts="2026-12-10T09:00:00.000000+00:00", model="model-early")
        late = cfg(session="s1", ts="2026-12-10T10:00:00.000000+00:00", model="model-late")
        for name, order in (("a", (early, late)), ("b", (late, early))):
            with Store(tmp_path / f"{name}.db") as store:
                for row in order:
                    store.write_facts(facts_of(row))
                (got,) = store.rows("SELECT session_id, model FROM request_configs")
                assert tuple(got) == ("s2", "model-early")

    def test_a_tie_on_time_goes_to_the_smaller_session_id_in_either_order(self, tmp_path):
        a = cfg(session="sess-a", model="model-a")
        b = cfg(session="sess-b", model="model-b")
        for name, order in (("1", (a, b)), ("2", (b, a))):
            with Store(tmp_path / f"{name}.db") as store:
                for row in order:
                    store.write_facts(facts_of(row))
                (got,) = store.rows("SELECT session_id FROM request_configs")
                assert got[0] == "sess-a"

    def test_a_row_without_its_key_is_rejected_like_other_facts(self, tmp_path):
        bad = cfg()
        bad["request_ref"] = None
        with Store(tmp_path / "cgw.db") as store, pytest.raises(KeyError):
            store.write_facts(facts_of(bad))


@pytest.fixture
def tree(tmp_path):
    return tmp_path / "claude"


@pytest.fixture
def db(tmp_path):
    return tmp_path / "cgw.db"


def ingest(tree, db, **kw):
    return run_ingest(tree / "projects", db, **kw)


class TestIngest:
    def test_requests_in_a_transcript_reach_the_table(self, tree, db):
        write_transcript(
            tree,
            "sess-a",
            assistant(msg="m1"),
            api_request(ref="r1"),
            api_request(ref="r2", ts="2026-12-10T10:00:05Z", effort="xhigh"),
        )
        ingest(tree, db)
        rows = q(db, "SELECT request_ref, session_id, effort FROM request_configs ORDER BY 1")
        assert rows == [
            {"request_ref": "r1", "session_id": "sess-a", "effort": "high"},
            {"request_ref": "r2", "session_id": "sess-a", "effort": "xhigh"},
        ]

    def test_a_subagent_transcript_contributes_too(self, tree, db):
        write_subagent(tree, "sess-a", "ag1", api_request(ref="sub-r", agentId="ag1"))
        ingest(tree, db)
        assert [r["request_ref"] for r in q(db, "SELECT request_ref FROM request_configs")] == [
            "sub-r"
        ]

    def test_a_second_ingest_adds_nothing(self, tree, db):
        write_transcript(tree, "sess-a", api_request(ref="r1"))
        ingest(tree, db)
        assert ingest(tree, db).rows_written == 0
        assert ingest(tree, db, full=True).rows_written == 0
        assert len(q(db, "SELECT * FROM request_configs")) == 1

    def test_an_appended_request_is_picked_up_incrementally(self, tree, db):
        path = write_transcript(tree, "sess-a", api_request(ref="r1"))
        ingest(tree, db)
        with open(path, "a") as f:
            f.write(json.dumps(api_request(ref="r2", ts="2026-12-10T10:01:00Z")) + "\n")
        ingest(tree, db)
        assert len(q(db, "SELECT * FROM request_configs")) == 2

    def test_the_same_request_in_two_transcripts_is_one_row_owned_by_the_smaller_session(
        self, tree, db
    ):
        for sid in ("sess-y", "sess-x"):
            write_transcript(tree, sid, api_request(ref="shared", session=sid))
        ingest(tree, db)
        assert q(db, "SELECT session_id FROM request_configs") == [{"session_id": "sess-x"}]

    def test_the_blob_record_is_not_read(self, tree, db):
        write_transcript(tree, "sess-a", {"type": "api-request-blob", "id": "b1", "blob": SECRET})
        ingest(tree, db)
        assert q(db, "SELECT * FROM request_configs") == []


def dump_everything(db) -> str:
    """Every table row and every view row, as text."""
    conn = sqlite3.connect(db)
    try:
        parts = ["\n".join(conn.iterdump())]
        views = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='view'")]
        for view in views:
            parts.append(repr(conn.execute(f"SELECT * FROM {view}").fetchall()))
        return "\n".join(parts)
    finally:
        conn.close()


class TestPrivacy:
    def test_planted_text_reaches_no_table_or_view(self, tree, db):
        write_transcript(
            tree,
            "sess-a",
            api_request(
                ref="r1",
                betas=("beta-a", FREE),
                safeguards=[SECRET, {"nested": SECRET}],
            ),
            api_request(ref="r2", effort=FREE, model=FREE, ts="2026-12-10T10:00:09Z"),
        )
        ingest(tree, db)
        assert SECRET not in dump_everything(db)
        rows = q(
            db, "SELECT betas_json, safeguards_count FROM request_configs WHERE request_ref='r1'"
        )
        assert json.loads(rows[0]["betas_json"]) == ["beta-a"]
        assert rows[0]["safeguards_count"] == 2

    def test_the_account_block_is_never_stored(self, tree, db):
        write_transcript(tree, "sess-a", api_request(ref="r1", safeguards=[SECRET]))
        ingest(tree, db)
        dump = dump_everything(db)
        assert SECRET not in dump
        columns = {c for r in q(db, "PRAGMA table_info(request_configs)") for c in [r["name"]]}
        assert columns == set(COLUMNS)


def build_v3(path, *, transcript):
    conn = sqlite3.connect(path)
    for statement in (*_V1, *_V2, *_V3):
        conn.execute(statement)
    conn.execute("INSERT INTO meta VALUES ('schema_version', '3')")
    stat = transcript.stat()
    conn.execute(
        "INSERT INTO transcript_files (path, dev, inode, size, mtime_ns, offset)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (str(transcript), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_size),
    )
    conn.commit()
    conn.close()


class TestSchemaV4:
    def test_the_schema_version_is_at_least_four(self):
        assert SCHEMA_VERSION >= 4

    def test_a_fresh_database_has_the_table_with_ref_as_primary_key(self, tmp_path):
        with Store(tmp_path / "cgw.db") as store:
            assert store.schema_version() == SCHEMA_VERSION
            info = store.rows("PRAGMA table_info(request_configs)")
        assert [r["name"] for r in info] == list(COLUMNS)
        assert [r["name"] for r in info if r["pk"]] == ["request_ref"]

    def test_a_v3_database_upgrades_and_forgets_its_offsets(self, tmp_path, tree):
        transcript = write_transcript(tree, "sess-a", assistant(msg="m1"))
        db = tmp_path / "old.db"
        build_v3(db, transcript=transcript)
        with Store(db) as store:
            assert store.schema_version() == SCHEMA_VERSION
            (file,) = store.transcript_files().values()
        assert file["offset"] == 0 and file["size"] is None and file["mtime_ns"] is None

    def test_already_ingested_files_yield_their_api_requests_after_the_upgrade(
        self, tmp_path, tree
    ):
        transcript = write_transcript(tree, "sess-a", assistant(msg="m1"), api_request(ref="r1"))
        db = tmp_path / "old.db"
        build_v3(db, transcript=transcript)  # the file looks fully ingested: offset at its end
        stats = ingest(tree, db)
        assert stats.files_opened == 1
        assert [r["request_ref"] for r in q(db, "SELECT request_ref FROM request_configs")] == [
            "r1"
        ]
        assert ingest(tree, db).files_opened == 0  # and only once

    def test_upgrading_twice_changes_nothing(self, tmp_path, tree):
        transcript = write_transcript(tree, "sess-a", api_request(ref="r1"))
        db = tmp_path / "old.db"
        build_v3(db, transcript=transcript)
        ingest(tree, db)
        for _ in range(2):
            with Store(db):
                pass
        assert len(q(db, "SELECT * FROM request_configs")) == 1
        assert q(db, "SELECT offset FROM transcript_files")[0]["offset"] > 0
