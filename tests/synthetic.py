"""Synthetic transcript records for the session-metrics tests.

Everything here is invented: ids, paths and text. Nothing is copied from a real transcript, because
this repository is public. ``SECRET`` is planted in every field the ADR says is never stored, so a
test can scan the whole database for it.
"""

import itertools
import json
from pathlib import Path

SECRET = "SECRET-SYNTHETIC-TEXT-9f3a"

_counter = itertools.count(1)

USAGE = {
    "input_tokens": 10,
    "output_tokens": 20,
    "cache_read_input_tokens": 300,
    "cache_creation_input_tokens": 40,
    "cache_creation": {"ephemeral_1h_input_tokens": 5},
    "output_tokens_details": {"thinking_tokens": 7},
    "server_tool_use": {"web_search_requests": 1, "web_fetch_requests": 2},
}


def _uuid() -> str:
    return f"uuid-{next(_counter):06d}"


def assistant(
    *,
    msg: str = "msg_1",
    session: str = "sess-a",
    ts: str = "2026-12-10T10:00:00.000Z",
    block: dict | None = None,
    model: str = "model-x",
    usage: dict | None = None,
    agent: str | None = None,
    uuid: str | None = None,
    stop_reason: str | None = "end_turn",
    **extra: object,
) -> dict:
    record: dict = {
        "type": "assistant",
        "uuid": uuid or _uuid(),
        "sessionId": session,
        "timestamp": ts,
        "version": "9.9.9",
        "entrypoint": "cli",
        "cwd": f"/home/user/{SECRET}",
        "gitBranch": f"branch-{SECRET}",
        "effort": "high",
        "perTurnEffort": "high",
        "requestedModel": model,
        "requestRef": f"ref-{msg}",
        "thinkingDurationMs": 1200,
        "message": {
            "id": msg,
            "model": model,
            "usage": USAGE if usage is None else usage,
            "stop_reason": stop_reason,
            "content": [block or {"type": "text", "text": SECRET}],
        },
    }
    if agent:
        record["agentId"] = agent
        record["isSidechain"] = True
    record.update(extra)
    return record


def tool_use(tool_id: str = "toolu_1", name: str = "Read") -> dict:
    return {"type": "tool_use", "id": tool_id, "name": name, "input": {"file_path": SECRET}}


def user(
    content: object = SECRET,
    *,
    session: str = "sess-a",
    ts: str = "2026-12-10T10:00:01.000Z",
    uuid: str | None = None,
    **extra: object,
) -> dict:
    record: dict = {
        "type": "user",
        "uuid": uuid or _uuid(),
        "sessionId": session,
        "timestamp": ts,
        "message": {"role": "user", "content": content},
    }
    record.update(extra)
    return record


def tool_result(tool_id: str = "toolu_1", *, is_error: bool | None = False, **kw: object) -> dict:
    block: dict = {"type": "tool_result", "tool_use_id": tool_id, "content": SECRET}
    if is_error is not None:
        block["is_error"] = is_error
    return user([block], **kw)


def system(
    subtype: str, *, session: str = "sess-a", ts: str = "2026-12-10T10:00:02.000Z", **extra: object
) -> dict:
    record: dict = {
        "type": "system",
        "subtype": subtype,
        "uuid": _uuid(),
        "sessionId": session,
        "timestamp": ts,
        "content": SECRET,
    }
    record.update(extra)
    return record


def lines(*records: dict) -> str:
    return "".join(json.dumps(r) + "\n" for r in records)


def write_transcript(
    root: Path, session: str, *records: dict, project: str = "-home-user-proj"
) -> Path:
    """``<root>/projects/<project>/<session>.jsonl``; returns the path."""
    path = root / "projects" / project / f"{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(lines(*records))
    return path


def write_subagent(
    root: Path, session: str, agent: str, *records: dict, project: str = "-home-user-proj"
) -> Path:
    path = root / "projects" / project / session / "subagents" / f"agent-{agent}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(lines(*records))
    return path


def api_request(
    *,
    ref: str = "req-0000000000000000000000000000001",
    session: str = "sess-a",
    ts: str = "2026-12-10T10:00:00.000Z",
    model: str = "model-x",
    max_tokens: object = 64000,
    betas: object = ("beta-a", "beta-b", "beta-c"),
    thinking: object = None,
    effort: object = "high",
    edits: object = None,
    params: dict | None = None,
    safeguards: object = ...,
    **extra: object,
) -> dict:
    """An ``api-request`` record shaped like the real ones; every free-text field holds SECRET.

    Only the keys the ADR lists are ever meant to be read; ``account`` and the rest are planted.
    """
    record: dict = {
        "type": "api-request",
        "id": ref,
        "timestamp": ts,
        "sessionId": session,
        "version": "9.9.9",
        "account": {"uuid": SECRET, "organization": SECRET},
        "base": SECRET,
        "tail": SECRET,
        "thread": SECRET,
        "keep": SECRET,
        "cacheControl": SECRET,
        "requestDigest": SECRET,
        "shapeHash": SECRET,
        "querySource": SECRET,
        "echoWireToolInputs": SECRET,
        "params": {
            "model": model,
            "max_tokens": max_tokens,
            "betas": list(betas) if isinstance(betas, tuple | list) else betas,
            "thinking": {"type": "adaptive", "display": "summarized"}
            if thinking is None
            else thinking,
            "output_config": {"effort": effort},
            "context_management": {
                "edits": [{"type": "clear_thinking_20251015", "keep": SECRET}]
                if edits is None
                else edits
            },
            "messages": [{"role": "user", "content": SECRET}],
        },
    }
    if params is not None:
        record["params"] = params
    if safeguards is not ...:
        # Real records carry it inside ``params`` (225 of 15,657 checked), never at the top.
        record["params"]["safeguards"] = safeguards
    record.update(extra)
    return record
