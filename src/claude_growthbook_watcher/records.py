"""One parsed transcript record -> facts. Pure: no files, no database.

Privacy (ADR 0003 section 7): only ids, counts, names and enum codes leave a record. Message text,
thinking, tool input and output, error messages, titles and paths are never read into a fact, so
they cannot be stored by accident. Every field is optional; a missing one becomes ``None``.
"""

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .times import utc_iso

SYNTHETIC_MODEL = "<synthetic>"

_COMMAND_NAME = re.compile(r"<command-name>\s*(/?[\w:.\-]{1,100})\s*</command-name>")
_ENUM = re.compile(r"[\w.\-]{1,100}")
# ADR 0003 amendment (2026-12-10): text Claude Code injects into a user record is not a prompt.
# The tag stored is always one of these literals, never text taken from the record.
_INJECTED_TAGS = (
    "local-command-stdout",
    "local-command-caveat",
    "local-command-stderr",
    "system-reminder",
    "wake",
    "bash-input",
    "bash-stdout",
    "bash-stderr",
    "ci-monitor-event",
)
_INJECTED = re.compile(r"<(" + "|".join(map(re.escape, _INJECTED_TAGS)) + r")[\s>]")
_MAX_ID = 200


@dataclass
class Facts:
    """What one record contributes. Dict keys are the column names of ADR 0003 section 6."""

    requests: list[dict] = field(default_factory=list)
    tool_calls: list[dict] = field(default_factory=list)
    tool_results: list[dict] = field(default_factory=list)
    marks: list[dict] = field(default_factory=list)
    sessions: list[dict] = field(default_factory=list)
    request_configs: list[dict] = field(default_factory=list)
    skipped: int = 0  # a wanted record that lacked a required key


def facts_from_record(record: Any, *, file_session_id: str | None = None) -> Facts:
    facts = Facts()
    if not isinstance(record, dict):
        return facts
    kind = record.get("type")
    if kind in ("assistant", "user", "system"):
        _entrypoint(record, facts)
    if kind == "assistant":
        _assistant(record, facts)
    elif kind == "user":
        _user(record, facts)
    elif kind == "system":
        _system(record, facts)
    elif kind == "cost-state":
        _cost_state(record, facts, file_session_id)
    elif kind == "derived-from":
        _derived_from(record, facts, file_session_id)
    elif kind == "api-request":
        _api_request(record, facts)
    return facts


def _text(value: Any) -> str | None:
    """A short identifier or enum string, else ``None``. Long values are not identifiers."""
    return value if isinstance(value, str) and 0 < len(value) <= _MAX_ID else None


def _enum(value: Any) -> str | None:
    return value if isinstance(value, str) and _ENUM.fullmatch(value) else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _number(value: Any) -> float | int | None:
    return value if isinstance(value, int | float) and not isinstance(value, bool) else None


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _ts(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None  # a time we cannot place is better skipped than guessed
    return utc_iso(moment)


def _entrypoint(record: dict, facts: Facts) -> None:
    session, entrypoint = _text(record.get("sessionId")), _enum(record.get("entrypoint"))
    if session is not None and entrypoint is not None:
        facts.sessions.append({"session_id": session, "entrypoint": entrypoint})


def _assistant(record: dict, facts: Facts) -> None:
    message = record.get("message")
    message_id = _text(message.get("id")) if isinstance(message, dict) else None
    session = _text(record.get("sessionId"))
    ts = _ts(record.get("timestamp"))
    model = _text(message.get("model")) if isinstance(message, dict) else None
    if message_id is None or session is None or ts is None or model is None:
        facts.skipped += 1
        return
    agent = _text(record.get("agentId"))
    if model == SYNTHETIC_MODEL:
        uuid = _text(record.get("uuid"))
        if record.get("isApiErrorMessage") is True:
            if uuid is None:
                facts.skipped += 1
                return
            facts.marks.append(
                _mark(
                    uuid,
                    session,
                    agent,
                    ts,
                    "api_error",
                    {
                        "apiErrorStatus": _int(record.get("apiErrorStatus")),
                        "apiErrorType": _enum(record.get("apiErrorType")),
                    },
                )
            )
        return
    usage = _dict(message.get("usage"))
    tokens_1h = _dict(usage.get("cache_creation")).get("ephemeral_1h_input_tokens")
    server_tools = _dict(usage.get("server_tool_use"))
    facts.requests.append(
        {
            "message_id": message_id,
            "session_id": session,
            "agent_id": agent,
            "ts": ts,
            "model": model,
            "requested_model": _text(record.get("requestedModel")),
            "effort": _enum(record.get("effort")),
            "per_turn_effort": _enum(record.get("perTurnEffort")),
            "cc_version": _text(record.get("version")),
            "stop_reason": _enum(message.get("stop_reason")),
            "input_tokens": _int(usage.get("input_tokens")),
            "output_tokens": _int(usage.get("output_tokens")),
            "cache_read_tokens": _int(usage.get("cache_read_input_tokens")),
            "cache_write_tokens": _int(usage.get("cache_creation_input_tokens")),
            "cache_write_1h_tokens": _int(tokens_1h),
            "thinking_tokens": _int(
                _dict(usage.get("output_tokens_details")).get("thinking_tokens")
            ),
            "web_searches": _int(server_tools.get("web_search_requests")),
            "web_fetches": _int(server_tools.get("web_fetch_requests")),
            "thinking_ms": _int(record.get("thinkingDurationMs")),
            "request_ref": _text(record.get("requestRef")),
        }
    )
    content = message.get("content")
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        tool_id, name = _text(block.get("id")), _text(block.get("name"))
        if tool_id is None or name is None:
            continue  # a block we cannot key; the request itself is still good
        facts.tool_calls.append(
            {
                "tool_use_id": tool_id,
                "message_id": message_id,
                "session_id": session,
                "agent_id": agent,
                "ts": ts,
                "name": name,
            }
        )


def _mark(
    uuid: str, session: str, agent: str | None, ts: str, kind: str, data: dict | None
) -> dict:
    return {
        "uuid": uuid,
        "session_id": session,
        "agent_id": agent,
        "ts": ts,
        "kind": kind,
        "data_json": None if data is None else json.dumps(data),
    }


def _user(record: dict, facts: Facts) -> None:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
    results = [b for b in blocks if b.get("type") == "tool_result"]
    if results:
        ts = _ts(record.get("timestamp"))
        if ts is None:
            facts.skipped += 1
            return
        for block in results:
            tool_id = _text(block.get("tool_use_id"))
            if tool_id is None:
                facts.skipped += 1
                continue
            flag = block.get("is_error")
            facts.tool_results.append(
                {
                    "tool_use_id": tool_id,
                    "ts": ts,
                    "is_error": int(flag) if isinstance(flag, bool) else None,
                }
            )
        return
    if record.get("isSidechain") or record.get("isMeta") or record.get("isCompactSummary"):
        return
    first_text = content if isinstance(content, str) else None
    if first_text is None:
        first_text = next(
            (
                b["text"]
                for b in blocks
                if b.get("type") == "text" and isinstance(b.get("text"), str)
            ),
            None,
        )
    origin = _dict(record.get("origin")).get("kind")
    data: dict | None = None
    injected = _INJECTED.match(first_text.lstrip()) if first_text is not None else None
    if injected is not None:
        kind, data = "injected", {"tag": injected.group(1)}
    elif first_text is not None and first_text.lstrip().startswith("<command-"):
        match = _COMMAND_NAME.search(first_text[:1000])
        if match is None:
            return
        kind, data = "command", {"name": match.group(1)}
    elif origin in (None, "human"):
        kind = "prompt"
    elif origin == "task-notification":
        kind = "notification"
    else:
        return
    uuid, session = _text(record.get("uuid")), _text(record.get("sessionId"))
    ts = _ts(record.get("timestamp"))
    if uuid is None or session is None or ts is None:
        facts.skipped += 1
        return
    facts.marks.append(_mark(uuid, session, None, ts, kind, data))


def _system(record: dict, facts: Facts) -> None:
    subtype = record.get("subtype")
    data: dict | None
    if subtype == "compact_boundary":
        meta = _dict(record.get("compactMetadata"))
        kind, data = (
            "compaction",
            {
                "trigger": _enum(meta.get("trigger")),
                "preTokens": _int(meta.get("preTokens")),
                "postTokens": _int(meta.get("postTokens")),
                "durationMs": _int(meta.get("durationMs")),
            },
        )
    elif subtype == "api_error":
        kind, data = (
            "api_retry",
            {
                "status": _int(_dict(record.get("error")).get("status")),
                "retryAttempt": _int(record.get("retryAttempt")),
                "maxRetries": _int(record.get("maxRetries")),
            },
        )
    elif subtype == "turn_duration":
        kind, data = (
            "turn_end",
            {
                "durationMs": _int(record.get("durationMs")),
                "messageCount": _int(record.get("messageCount")),
            },
        )
    elif subtype == "model_refusal_fallback":
        kind, data = "refusal_fallback", None
    elif subtype == "model_refusal_no_fallback":
        # Enum fields only: apiRefusalExplanation and content are free text, requestId and
        # refusedUserMessageUuid are links into text we do not keep.
        kind, data = (
            "refusal_no_fallback",
            {
                "apiRefusalCategory": _enum(record.get("apiRefusalCategory")),
                "originalModel": _enum(record.get("originalModel")),
            },
        )
    else:
        return
    uuid, session = _text(record.get("uuid")), _text(record.get("sessionId"))
    ts = _ts(record.get("timestamp"))
    if uuid is None or session is None or ts is None:
        facts.skipped += 1
        return
    facts.marks.append(_mark(uuid, session, _text(record.get("agentId")), ts, kind, data))


def _cost_state(record: dict, facts: Facts, file_session_id: str | None) -> None:
    # A copied-in cost-state of another session says nothing about this one.
    if file_session_id is None or record.get("sessionId") != file_session_id:
        return
    row: dict = {"session_id": file_session_id}
    cost = _number(record.get("totalCostUSD"))
    if cost is not None:
        row["cost_usd"] = float(cost)
    # ADR reading: totalAPIDuration and totalToolDuration are milliseconds (unverified; the
    # transcripts do not name a unit, and the sibling durationMs fields are milliseconds).
    for column, key in (
        ("lines_added", "totalLinesAdded"),
        ("lines_removed", "totalLinesRemoved"),
        ("api_duration_ms", "totalAPIDuration"),
        ("tool_duration_ms", "totalToolDuration"),
    ):
        value = _int(record.get(key))
        if value is not None:
            row[column] = value
    if len(row) > 1:
        facts.sessions.append(row)


def _derived_from(record: dict, facts: Facts, file_session_id: str | None) -> None:
    entries = record.get("sessions")
    if file_session_id is None or not isinstance(entries, list) or not entries:
        return
    first = _dict(entries[0])
    parent = _text(first.get("id"))
    if parent is None:
        return
    facts.sessions.append(
        {
            "session_id": file_session_id,
            "derived_from": parent,
            "derived_via": _enum(first.get("via")),
        }
    )


def _api_request(record: dict, facts: Facts) -> None:
    """The settings one request was sent with (ADR 0003 stage C).

    Read: ``id``, ``timestamp``, ``sessionId`` and, from ``params``, the model, ``max_tokens``,
    ``betas``, ``thinking``, ``output_config.effort`` and the *types* of
    ``context_management.edits``.
    Never read: ``account``, ``keep``, ``messages`` and the rest. ``safeguards`` is only counted.
    Betas and edit types must look like identifiers, so free text cannot get in through them.
    """
    ref, session = _text(record.get("id")), _text(record.get("sessionId"))
    ts = _ts(record.get("timestamp"))
    if ref is None or session is None or ts is None:
        facts.skipped += 1
        return
    params = _dict(record.get("params"))
    thinking = _dict(params.get("thinking"))
    raw_betas = params.get("betas")
    betas = sorted(
        {b for b in raw_betas if _enum(b) is not None} if isinstance(raw_betas, list) else ()
    )
    raw_edits = _dict(params.get("context_management")).get("edits")
    edits = [
        kind
        for edit in (raw_edits if isinstance(raw_edits, list) else [])
        if (kind := _enum(_dict(edit).get("type"))) is not None
    ]
    safeguards = params.get("safeguards")
    row = {
        "request_ref": ref,
        "ts": ts,
        "session_id": session,
        "model": _enum(params.get("model")),
        "max_tokens": _int(params.get("max_tokens")),
        "effort": _enum(_dict(params.get("output_config")).get("effort")),
        "thinking_type": _enum(thinking.get("type")),
        "thinking_display": _enum(thinking.get("display")),
        "thinking_budget": _int(thinking.get("budget_tokens")),
        "betas_json": json.dumps(betas),
        "context_edits_json": json.dumps(edits),
        "safeguards_count": len(safeguards) if isinstance(safeguards, list) else None,
    }
    # Not the ref, time, session or safeguards count: two requests with the same settings must
    # share a hash, and the hash is over what was kept, so a dropped value cannot split a config.
    identity = [row[k] for k in ("model", "max_tokens", "effort", "thinking_type")]
    identity += [row["thinking_display"], row["thinking_budget"], betas, edits]
    digest = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode())
    row["config_hash"] = digest.hexdigest()[:16]
    facts.request_configs.append(row)
