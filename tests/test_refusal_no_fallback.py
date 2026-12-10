"""`system/model_refusal_no_fallback` becomes a `refusal_no_fallback` mark (enum fields only)."""

import json
import sqlite3

import pytest
from synthetic import SECRET, assistant, system, write_transcript

from claude_growthbook_watcher.ingest import run_ingest
from claude_growthbook_watcher.records import facts_from_record

# ADR reading: the new mark kind is `refusal_no_fallback`, `data_json` holds exactly the keys
# `apiRefusalCategory` and `originalModel`, each passed through the same enum check as the other
# marks' enum fields (a value outside `[\w.\-]{1,100}` becomes null). `requestId`,
# `refusedUserMessageUuid`, `apiRefusalExplanation` and `content` are never stored.
# ADR reading: this reverses the stage A reading in test_records.py (no_fallback was ignored);
# the old assertion there was removed.


def refusal(**extra):
    base = {
        "apiRefusalCategory": "cyber",
        "originalModel": "model-x",
        "requestId": "req_synthetic_1",
        "refusedUserMessageUuid": "uuid-refused-1",
        "apiRefusalExplanation": f"explanation {SECRET}",
    }
    return system("model_refusal_no_fallback", **(base | extra))


def only_mark(record):
    (mark,) = facts_from_record(record).marks
    return mark


def test_it_is_a_mark_of_its_own_kind():
    mark = only_mark(refusal())
    assert mark["kind"] == "refusal_no_fallback"
    assert (mark["session_id"], mark["ts"]) == ("sess-a", "2026-12-10T10:00:02.000000+00:00")


def test_data_is_the_two_enum_fields_only():
    assert json.loads(only_mark(refusal())["data_json"]) == {
        "apiRefusalCategory": "cyber",
        "originalModel": "model-x",
    }


def test_the_fallback_variant_is_unchanged():
    mark = only_mark(system("model_refusal_fallback"))
    assert mark["kind"] == "refusal_fallback"


@pytest.mark.parametrize("field", ["apiRefusalCategory", "originalModel"])
def test_a_free_text_value_in_an_enum_field_is_not_stored(field):
    mark = only_mark(refusal(**{field: f"has spaces and {SECRET}"}))
    data = json.loads(mark["data_json"])
    assert data[field] is None
    assert SECRET not in json.dumps(mark)


@pytest.mark.parametrize("value", [None, 5, ["cyber"], {"a": 1}, ""])
def test_non_string_enum_values_become_null(value):
    data = json.loads(only_mark(refusal(apiRefusalCategory=value))["data_json"])
    assert data["apiRefusalCategory"] is None


def test_missing_optional_fields_are_still_a_mark():
    record = refusal()
    for key in ("apiRefusalCategory", "originalModel", "requestId", "refusedUserMessageUuid"):
        del record[key]
    mark = only_mark(record)
    assert json.loads(mark["data_json"]) == {"apiRefusalCategory": None, "originalModel": None}


def test_without_uuid_session_or_timestamp_it_is_skipped_and_counted():
    for drop in ("uuid", "sessionId", "timestamp"):
        record = refusal()
        del record[drop]
        facts = facts_from_record(record)
        assert facts.marks == [] and facts.skipped == 1


def test_nothing_free_text_or_linking_survives_in_any_fact():
    facts = facts_from_record(refusal())
    dumped = repr(vars(facts))
    assert SECRET not in dumped
    assert "req_synthetic_1" not in dumped and "uuid-refused-1" not in dumped


def test_end_to_end_the_mark_is_stored_and_the_secret_is_not(tmp_path):
    tree, db = tmp_path / "claude", tmp_path / "cgw.db"
    write_transcript(
        tree, "sess-a", assistant(msg="m1"), refusal(), system("model_refusal_fallback")
    )
    run_ingest(tree / "projects", db)
    conn = sqlite3.connect(db)
    try:
        kinds = [r[0] for r in conn.execute("SELECT kind FROM marks ORDER BY kind")]
        assert kinds == ["refusal_fallback", "refusal_no_fallback"]
        (data,) = conn.execute(
            "SELECT data_json FROM marks WHERE kind='refusal_no_fallback'"
        ).fetchone()
        assert json.loads(data) == {"apiRefusalCategory": "cyber", "originalModel": "model-x"}
        for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
        ):
            for row in conn.execute(f"SELECT * FROM {name}"):  # noqa: S608 - names from sqlite_master
                assert SECRET not in repr(row), name
    finally:
        conn.close()
