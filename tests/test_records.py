"""One parsed transcript record -> facts. Pure: fixtures are dicts, no files."""

import json

import pytest
from synthetic import SECRET, USAGE, assistant, system, tool_result, tool_use, user

from claude_growthbook_watcher.records import Facts, facts_from_record

# ADR reading: facts_from_record(record, *, file_session_id=None) -> Facts. Facts has list-of-dict
# attributes `requests`, `tool_calls`, `tool_results`, `marks`, `sessions` (dict keys are the
# column names of ADR section 6) and `skipped: int` (1 when a wanted record lacks a required key).
# ADR reading: `ts` in every fact is already `utc_iso`-normalised.
# ADR reading: mark `data_json` is a JSON string whose keys are the ADR's own field names
# (preTokens, durationMs, retryAttempt, apiErrorStatus, ...); command marks carry the name.


def only(items: list[dict]) -> dict:
    assert len(items) == 1, items
    return items[0]


def data(mark: dict) -> dict:
    return json.loads(mark["data_json"])


class TestAssistant:
    def test_request_fields(self):
        facts = facts_from_record(assistant(msg="msg_1", agent="ag1", uuid="u1"))
        req = only(facts.requests)
        assert req["message_id"] == "msg_1"
        assert req["session_id"] == "sess-a"
        assert req["agent_id"] == "ag1"
        assert req["ts"] == "2026-12-10T10:00:00.000000+00:00"
        assert req["model"] == "model-x"
        assert req["requested_model"] == "model-x"
        assert req["effort"] == "high"
        assert req["per_turn_effort"] == "high"
        assert req["cc_version"] == "9.9.9"
        assert req["stop_reason"] == "end_turn"
        assert req["thinking_ms"] == 1200
        assert req["request_ref"] == "ref-msg_1"

    def test_token_columns(self):
        req = only(facts_from_record(assistant()).requests)
        assert req["input_tokens"] == 10
        assert req["output_tokens"] == 20
        assert req["cache_read_tokens"] == 300
        assert req["cache_write_tokens"] == 40
        assert req["cache_write_1h_tokens"] == 5
        assert req["thinking_tokens"] == 7
        assert req["web_searches"] == 1
        assert req["web_fetches"] == 2

    def test_missing_optional_fields_are_none_not_zero(self):
        rec = assistant(usage={"input_tokens": 3})
        for key in ("effort", "perTurnEffort", "requestedModel", "thinkingDurationMs", "version"):
            rec.pop(key)
        req = only(facts_from_record(rec).requests)
        assert req["input_tokens"] == 3
        for column in (
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "cache_write_1h_tokens",
            "thinking_tokens",
            "web_searches",
            "web_fetches",
            "effort",
            "per_turn_effort",
            "requested_model",
            "thinking_ms",
            "cc_version",
        ):
            assert req[column] is None, column

    def test_main_request_has_no_agent_id(self):
        assert only(facts_from_record(assistant()).requests)["agent_id"] is None

    def test_z_and_offset_timestamps_normalise_to_the_same_string(self):
        z = only(facts_from_record(assistant(ts="2026-12-10T10:00:00.000Z")).requests)["ts"]
        off = only(facts_from_record(assistant(ts="2026-12-10T10:00:00+00:00")).requests)["ts"]
        assert z == off
        later = only(facts_from_record(assistant(ts="2026-12-10T10:00:00.250Z")).requests)["ts"]
        assert off < later

    def test_each_block_record_yields_the_same_request_row_key(self):
        # One API response split over records: the key is message.id, so the store dedupes.
        first = only(facts_from_record(assistant(msg="m", ts="2026-12-10T10:00:00.000Z")).requests)
        second = only(
            facts_from_record(
                assistant(msg="m", ts="2026-12-10T10:00:01.000Z", block=tool_use("t1"))
            ).requests
        )
        assert first["message_id"] == second["message_id"] == "m"
        assert first["input_tokens"] == second["input_tokens"] == 10

    def test_tool_use_blocks_become_tool_calls_with_names_only(self):
        facts = facts_from_record(assistant(msg="m", block=tool_use("toolu_9", "Bash")))
        call = only(facts.tool_calls)
        assert call["tool_use_id"] == "toolu_9"
        assert call["message_id"] == "m"
        assert call["session_id"] == "sess-a"
        assert call["name"] == "Bash"
        assert SECRET not in json.dumps(facts, default=vars)

    def test_text_block_has_no_tool_calls(self):
        assert facts_from_record(assistant()).tool_calls == []

    def test_synthetic_model_is_an_api_error_mark_not_a_request(self):
        rec = assistant(
            model="<synthetic>",
            uuid="err1",
            isApiErrorMessage=True,
            apiErrorStatus=429,
            apiErrorType="rate_limit_error",
        )
        facts = facts_from_record(rec)
        assert facts.requests == []
        mark = only(facts.marks)
        assert (mark["uuid"], mark["kind"], mark["session_id"]) == ("err1", "api_error", "sess-a")
        assert data(mark) == {"apiErrorStatus": 429, "apiErrorType": "rate_limit_error"}

    def test_api_error_without_status_keeps_the_mark(self):
        rec = assistant(model="<synthetic>", isApiErrorMessage=True, apiErrorType="overloaded")
        mark = only(facts_from_record(rec).marks)
        assert data(mark).get("apiErrorStatus") is None
        assert data(mark)["apiErrorType"] == "overloaded"

    def test_refusal_stop_reason_is_kept_on_the_request(self):
        req = only(facts_from_record(assistant(stop_reason="refusal")).requests)
        assert req["stop_reason"] == "refusal"

    def test_no_text_or_tool_input_survives_anywhere(self):
        facts = facts_from_record(assistant(block=tool_use()))
        assert SECRET not in repr(vars(facts))

    @pytest.mark.parametrize("drop", ["message_id", "timestamp"])
    def test_missing_required_key_is_skipped_and_counted(self, drop):
        rec = assistant()
        if drop == "message_id":
            del rec["message"]["id"]
        else:
            del rec["timestamp"]
        facts = facts_from_record(rec)
        assert facts.requests == [] and facts.tool_calls == []
        assert facts.skipped == 1

    def test_unparseable_timestamp_is_skipped(self):
        facts = facts_from_record(assistant(ts="yesterday-ish"))
        assert facts.requests == [] and facts.skipped == 1

    def test_message_that_is_not_an_object_is_skipped(self):
        rec = assistant()
        rec["message"] = "oops"
        assert facts_from_record(rec).skipped == 1


class TestUserTurns:
    def kinds(self, rec: dict) -> list[str]:
        return [m["kind"] for m in facts_from_record(rec).marks]

    def test_plain_string_prompt(self):
        mark = only(facts_from_record(user("hello", uuid="p1")).marks)
        assert (mark["uuid"], mark["kind"]) == ("p1", "prompt")
        assert mark["ts"] == "2026-12-10T10:00:01.000000+00:00"

    def test_text_block_list_prompt(self):
        assert self.kinds(user([{"type": "text", "text": "hi"}])) == ["prompt"]

    def test_origin_human_is_a_prompt(self):
        assert self.kinds(user("hi", origin={"kind": "human"})) == ["prompt"]

    def test_task_notification_is_its_own_kind(self):
        assert self.kinds(user("done", origin={"kind": "task-notification"})) == ["notification"]

    def test_is_meta_is_not_a_turn(self):
        assert self.kinds(user("auto continue", isMeta=True)) == []

    def test_compact_summary_is_not_a_turn(self):
        assert self.kinds(user("summary", isCompactSummary=True)) == []

    def test_slash_command_is_a_command_mark_with_name_only(self):
        content = f"<command-name>/model</command-name><command-args>{SECRET}</command-args>"
        facts = facts_from_record(user(content))
        mark = only(facts.marks)
        assert mark["kind"] == "command"
        assert "/model" in mark["data_json"]
        assert SECRET not in mark["data_json"]

    @pytest.mark.parametrize(
        "tag",
        [
            "local-command-stdout",
            "local-command-caveat",
            "local-command-stderr",
            "system-reminder",
            "wake",
            "bash-input",
            "bash-stdout",
            "bash-stderr",
            "ci-monitor-event",
        ],
    )
    def test_injected_text_is_an_injected_mark_not_a_prompt(self, tag):
        mark = only(facts_from_record(user(f"  \n<{tag}>{SECRET}</{tag}>", uuid="i1")).marks)
        assert mark["kind"] == "injected"
        assert json.loads(mark["data_json"]) == {"tag": tag}
        assert SECRET not in mark["data_json"]

    def test_injected_text_in_a_block_list_is_also_injected(self):
        content = [{"type": "text", "text": f"<system-reminder>{SECRET}</system-reminder>"}]
        mark = only(facts_from_record(user(content)).marks)
        assert (mark["kind"], json.loads(mark["data_json"])) == (
            "injected",
            {"tag": "system-reminder"},
        )

    @pytest.mark.parametrize(
        "content",
        [
            f"<pasted_content>{SECRET}</pasted_content>",
            f"<launch-selected-element>{SECRET}</launch-selected-element>",
            f"<some-unknown-tag>{SECRET}</some-unknown-tag>",
            f"look at <system-reminder>{SECRET}</system-reminder> in the middle",
            [{"type": "image", "source": {"data": "AAAA"}}],
        ],
    )
    def test_other_tags_and_image_only_content_stay_prompts(self, content):
        mark = only(facts_from_record(user(content)).marks)
        assert mark["kind"] == "prompt"
        assert mark["data_json"] is None

    def test_a_tag_outside_the_allow_list_is_never_stored_as_a_tag(self):
        marks = facts_from_record(user(f"<wake-{SECRET}>x</wake-{SECRET}>")).marks
        assert all(SECRET not in (m["data_json"] or "") for m in marks)

    def test_sidechain_user_records_are_not_turns(self):
        assert self.kinds(user("subagent prompt", isSidechain=True, agentId="ag1")) == []

    def test_tool_results_are_not_turns_but_are_results(self):
        facts = facts_from_record(tool_result("toolu_1", is_error=True, ts="2026-12-10T10:00:03Z"))
        assert facts.marks == []
        res = only(facts.tool_results)
        assert res["tool_use_id"] == "toolu_1"
        assert res["is_error"] in (1, True)
        assert res["ts"] == "2026-12-10T10:00:03.000000+00:00"

    def test_tool_result_error_flag_absent_is_none(self):
        res = only(facts_from_record(tool_result(is_error=None)).tool_results)
        assert res["is_error"] is None

    def test_tool_result_false_is_zero_not_none(self):
        res = only(facts_from_record(tool_result(is_error=False)).tool_results)
        assert res["is_error"] in (0, False) and res["is_error"] is not None

    def test_sidechain_tool_result_is_still_recorded(self):
        rec = tool_result("toolu_2", isSidechain=True, agentId="ag1")
        assert only(facts_from_record(rec).tool_results)["tool_use_id"] == "toolu_2"

    def test_no_prompt_text_is_stored(self):
        facts = facts_from_record(user(SECRET))
        assert SECRET not in repr(vars(facts))

    def test_user_without_uuid_is_skipped(self):
        rec = user("hi")
        del rec["uuid"]
        facts = facts_from_record(rec)
        assert facts.marks == [] and facts.skipped == 1


class TestSystem:
    def test_compaction_boundary(self):
        rec = system(
            "compact_boundary",
            compactMetadata={
                "trigger": "auto",
                "preTokens": 150000,
                "postTokens": 9000,
                "durationMs": 4200,
            },
        )
        # ADR reading: all four numbers sit under `compactMetadata` (the ADR lists the fields,
        # not the nesting).
        mark = only(facts_from_record(rec).marks)
        assert mark["kind"] == "compaction"
        assert data(mark) == {
            "trigger": "auto",
            "preTokens": 150000,
            "postTokens": 9000,
            "durationMs": 4200,
        }

    def test_retry_is_an_api_retry_mark(self):
        rec = system(
            "api_error",
            retryAttempt=2,
            maxRetries=10,
            error={"status": 529, "message": SECRET},
        )
        mark = only(facts_from_record(rec).marks)
        assert mark["kind"] == "api_retry"
        assert data(mark) == {"status": 529, "retryAttempt": 2, "maxRetries": 10}
        assert SECRET not in mark["data_json"]

    def test_retry_without_status(self):
        mark = only(
            facts_from_record(system("api_error", retryAttempt=1, maxRetries=3, error={})).marks
        )
        assert data(mark)["status"] is None

    def test_turn_duration(self):
        mark = only(
            facts_from_record(system("turn_duration", durationMs=5000, messageCount=7)).marks
        )
        assert mark["kind"] == "turn_end"
        assert data(mark) == {"durationMs": 5000, "messageCount": 7}

    def test_refusal_fallback_is_a_mark(self):
        mark = only(facts_from_record(system("model_refusal_fallback")).marks)
        assert mark["kind"] == "refusal_fallback"

    def test_refusal_without_fallback_is_not_a_mark(self):
        # ADR reading: section 3 counts `refusal_fallback` marks only; no_fallback is not listed.
        assert facts_from_record(system("model_refusal_no_fallback")).marks == []

    def test_other_system_subtypes_are_ignored(self):
        facts = facts_from_record(system("informational"))
        assert facts.marks == [] and facts.skipped == 0


class TestSessionRecords:
    def test_cost_state_of_the_files_own_session(self):
        rec = {
            "type": "cost-state",
            "sessionId": "sess-a",
            "totalCostUSD": 1.25,
            "totalLinesAdded": 10,
            "totalLinesRemoved": 2,
            "modelUsage": {"model-x": {"inputTokens": 1}},
        }
        # ADR reading: field names totalCostUSD / totalLinesAdded / totalLinesRemoved (ADR 0003
        # context table); the api/tool duration columns are not asserted in stage A.
        sess = only(facts_from_record(rec, file_session_id="sess-a").sessions)
        assert sess["session_id"] == "sess-a"
        assert sess["cost_usd"] == 1.25
        assert sess["lines_added"] == 10
        assert sess["lines_removed"] == 2

    def test_cost_state_durations(self):
        # ADR reading: totalAPIDuration / totalToolDuration are milliseconds.
        rec = {
            "type": "cost-state",
            "sessionId": "sess-a",
            "totalAPIDuration": 12345,
            "totalToolDuration": 678,
        }
        sess = only(facts_from_record(rec, file_session_id="sess-a").sessions)
        assert sess["api_duration_ms"] == 12345
        assert sess["tool_duration_ms"] == 678

    def test_cost_state_durations_of_another_session_are_ignored(self):
        rec = {"type": "cost-state", "sessionId": "sess-old", "totalAPIDuration": 5}
        assert facts_from_record(rec, file_session_id="sess-a").sessions == []

    @pytest.mark.parametrize("maker", [assistant, user, lambda **kw: system("x", **kw)])
    def test_entrypoint_is_captured_from_assistant_user_and_system(self, maker):
        rec = maker(entrypoint="cli")
        rec["entrypoint"] = "cli"
        sess = only([s for s in facts_from_record(rec).sessions if "entrypoint" in s])
        assert sess == {"session_id": "sess-a", "entrypoint": "cli"}

    def test_entrypoint_that_is_not_an_enum_is_dropped(self):
        rec = assistant(entrypoint=f"{SECRET} with spaces!")
        assert [s for s in facts_from_record(rec).sessions if s.get("entrypoint")] == []

    def test_cost_state_of_a_copied_other_session_is_ignored(self):
        rec = {"type": "cost-state", "sessionId": "sess-old", "totalCostUSD": 9.0}
        assert facts_from_record(rec, file_session_id="sess-a").sessions == []

    def test_derived_from_uses_the_first_entry_and_the_files_session(self):
        rec = {
            "type": "derived-from",
            "sessions": [
                {"id": "sess-parent", "type": "x", "via": "clear"},
                {"id": "sess-grand", "type": "x", "via": "resume"},
            ],
        }
        sess = only(facts_from_record(rec, file_session_id="sess-a").sessions)
        assert sess["session_id"] == "sess-a"
        assert sess["derived_from"] == "sess-parent"
        assert sess["derived_via"] == "clear"

    def test_derived_from_without_a_file_session_is_skipped(self):
        rec = {"type": "derived-from", "sessions": [{"id": "p", "via": "launch"}]}
        assert facts_from_record(rec).sessions == []

    def test_derived_from_empty_list_is_harmless(self):
        rec = {"type": "derived-from", "sessions": []}
        assert facts_from_record(rec, file_session_id="sess-a").sessions == []


class TestRobustness:
    @pytest.mark.parametrize(
        "record",
        [
            {},
            {"type": "mode", "mode": "plan"},
            {"type": "last-prompt", "lastPrompt": SECRET},
            {"type": "api-request-blob", "blob": SECRET},
            {"type": "file-history-snapshot", "snapshot": {}},
            {"type": 5},
            {"type": "assistant"},
            {"type": "user", "message": None},
            {"type": "system"},
            {"type": "cost-state"},
            {"type": "derived-from", "sessions": "nope"},
            [],
            "text",
            None,
        ],
    )
    def test_unknown_or_malformed_records_never_raise(self, record):
        facts = facts_from_record(record)
        assert isinstance(facts, Facts)
        assert facts.requests == [] and facts.marks == [] and facts.tool_results == []
        assert SECRET not in repr(vars(facts))

    def test_usage_with_wrong_types_does_not_raise(self):
        rec = assistant(usage={"input_tokens": "many", "cache_creation": "x"})
        facts = facts_from_record(rec)
        assert len(facts.requests) <= 1

    def test_empty_facts_is_constructible(self):
        facts = Facts()
        assert facts.requests == [] and facts.skipped == 0

    def test_usage_constant_is_not_mutated(self):
        facts_from_record(assistant())
        assert USAGE["input_tokens"] == 10
