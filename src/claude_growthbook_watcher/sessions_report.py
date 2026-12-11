"""``cgw sessions``: one block per session, from the ``session_metrics`` view.

Read-only. Shows numbers, names and ids only; the database holds no message text to show.
Times are stored as UTC and shown in local time, as in ``report.py``.
"""

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from sqlite3 import OperationalError, Row
from typing import Any

from .store import Store

#: A session whose newest fact is younger than this is probably still running.
ACTIVE_WITHIN = timedelta(minutes=10)

_WORDS = {"before_log": "before log", "gap_changed": "gap?", "down": "down"}
#: Why a session has no client flag state (ADR 0006): the cache-level words plus four of its own.
_CLIENT_WORDS = _WORDS | {
    "unmapped": "client?",
    "pending": "pending ingest",
    "no_state": "no client state",
    "ambiguous": "writer?",
}
_TOP_TOOLS = 5


def query_sessions(
    store: Store,
    *,
    since: str | None = None,
    project: str | None = None,
    model: str | None = None,
    limit: int | None = None,
) -> list[Row]:
    """Sessions oldest first; with ``limit``, the newest N. ``since`` filters on the start."""
    clauses: list[str] = []
    params: list[Any] = []
    if since is not None:
        clauses.append("start_ts >= ?")
        params.append(since)
    if project is not None:
        clauses.append("project GLOB ?")
        params.append(project)
    if model is not None:
        clauses.append(
            "EXISTS (SELECT 1 FROM requests q WHERE q.session_id = session_metrics.session_id"
            " AND q.model GLOB ?)"
        )
        params.append(model)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT * FROM session_metrics{where} ORDER BY start_ts DESC, session_id DESC"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return list(reversed(store.rows(sql, params)))


def header(store: Store) -> str:
    row = store.rows("SELECT MAX(ingested_at) AS last, COUNT(*) AS n FROM transcript_files")[0]
    last = _local(row["last"])
    when = f"{last:%Y-%m-%d %H:%M}" if last else "never"
    return f"last ingest {when}, {_count(row['n'], 'file')} tracked"


def render(
    store: Store, sessions: Sequence[Row], *, verbose: bool = False, now: datetime | None = None
) -> list[str]:
    now = datetime.now(UTC) if now is None else now
    lines = [header(store)]
    day = None
    for session in sessions:
        start = _local(session["start_ts"])
        heading = f"{start:%Y-%m-%d (%A)}" if start else "unknown date"
        if heading != day:
            day = heading
            lines += ["", heading]
        lines += _block(store, session, start, verbose=verbose, now=now)
    return lines


def _block(
    store: Store, s: Row, start: datetime | None, *, verbose: bool, now: datetime
) -> list[str]:
    end = _parse(s["end_ts"])
    begun = _parse(s["start_ts"])
    span = _duration(end - begun) if begun and end else "?"
    active = end is not None and now - end < ACTIVE_WITHIN
    first = (
        f"  {start:%H:%M}  {s['project'] or '-'}  {span}  {_model(s)}  "
        f"{_count(s['prompts'], 'prompt')}  {s['requests_main']} req (+{s['requests_sub']} sub)"
        if start
        else f"  --:--  {s['project'] or '-'}"
    )
    if active:
        first += "  (active)"
    second = (
        f"{_count(s['tool_calls'], 'tool')} ({s['tool_errors']} err)  out {_si(s['output_tokens'])}"
        f"  think {_si(s['thinking_tokens'])}  cache {_cache(s)}  "
        f"{_count(s['compactions'], 'compact')}  {s['api_errors']} err/{s['api_retries']} retry"
    )
    refusals = (s["refusal_requests"] or 0) + s["refusal_fallbacks"] + s["refusal_no_fallbacks"]
    if refusals:
        second += f"  {_count(refusals, 'refusal')}"
    lines = [first, f"         {second}", f"         {_flags(s)}"]
    if verbose:
        lines.append(f"         {_cache_flags(s)}")
        lines += _verbose(store, s)
    return lines


def _verbose(store: Store, s: Row) -> list[str]:
    out = []
    for m in store.rows(
        "SELECT model, requests, output_tokens, thinking_tokens FROM session_model_metrics"
        " WHERE session_id = ? ORDER BY requests DESC, model",
        (s["session_id"],),
    ):
        out.append(
            f"         model {m['model']}: {m['requests']} req, out {_si(m['output_tokens'])}, "
            f"think {_si(m['thinking_tokens'])}"
        )
    tools = store.rows(
        "SELECT name, COUNT(*) AS n FROM tool_calls WHERE session_id = ?"
        " GROUP BY name ORDER BY n DESC, name LIMIT ?",
        (s["session_id"], _TOP_TOOLS),
    )
    if tools:
        out.append("         tools " + ", ".join(f"{t['name']} {t['n']}" for t in tools))
    out += _configs(store, s["session_id"])
    if s["derived_from"]:
        via = f" ({s['derived_via']})" if s["derived_via"] else ""
        out.append(f"         derived from {s['derived_from']}{via}")
    if s["cost_usd"] is not None:
        out.append(f"         cost ${s['cost_usd']:.2f} (as reported by Claude Code)")
    return out


def _configs(store: Store, session_id: str) -> list[str]:
    """Distinct request configs in order of first use; later ones show betas against the first.

    A database from before schema version 4 has no table: that is no configs, not an error.
    """
    try:
        found = store.rows(
            "SELECT config_hash, betas_json FROM request_configs WHERE session_id = ?"
            " ORDER BY ts, request_ref",
            (session_id,),
        )
    except OperationalError:
        return []
    configs: dict[str, set[str]] = {}
    for row in found:
        if row["config_hash"] not in configs:
            try:
                configs[row["config_hash"]] = set(json.loads(row["betas_json"] or "[]"))
            except ValueError:
                configs[row["config_hash"]] = set()
    if not configs:
        return []
    first = next(iter(configs.values()))
    hashes = list(configs)
    out = [f"         configs {hashes[0]}"]
    for name in hashes[1:]:
        changes = [f"+{b}" for b in sorted(configs[name] - first)]
        changes += [f"-{b}" for b in sorted(first - configs[name])]
        out.append("                 " + "  ".join([name, *changes]))
    return out


def _flags(s: Row) -> str:
    """The session's own client's flag state (ADR 0006), or why there is none."""
    start, settled = s["client_wm_start"], s["client_wm_settled"]
    changes = s["client_changes_during"]
    parts = []
    if start is None:
        word = _CLIENT_WORDS.get(s["client_coverage_start"], "unknown")
        head = f"flags {word}"
        if settled is not None:
            parts.append(f"settled #{settled}")
    else:
        head = f"flags {s['client_kind']} #{start}"
        if settled is not None:
            parts.append(f"settled #{settled}")
        else:
            parts.append(f"settled {_CLIENT_WORDS.get(s['client_coverage_settled'], '?')}")
    if parts and changes is not None:
        parts.append(f"{_count(changes, 'change')} during")
    return f"{head} ({', '.join(parts)})" if parts else head


def _cache_flags(s: Row) -> str:
    """The cache-level state, whichever client wrote it (what ``flags`` meant before ADR 0006)."""
    start, settled = s["flags_wm_start"], s["flags_wm_settled"]
    passes = s["flag_passes_during"]
    during = f"{passes} pass during" if passes == 1 else f"{passes} passes during"
    if start is None:
        word = _WORDS.get(s["coverage_start"], "unknown")
        if settled is None:
            return f"cache flags {word}"
        return f"cache flags {word} (settled #{settled}, {during})"
    settled_text = f"#{settled}" if settled is not None else _WORDS.get(s["coverage_settled"], "?")
    return f"cache flags #{start} (settled {settled_text}, {during})"


def _model(s: Row) -> str:
    model = (s["model"] or "-").removeprefix("claude-")
    effort = s["effort"] or "-"
    extra = ""
    if s["model_switches"] or s["effort_switches"]:
        n = (s["model_switches"] or 0) + (s["effort_switches"] or 0)
        extra = f" (+{n} switch)" if n == 1 else f" (+{n} switches)"
    return f"{model}/{effort}{extra}"


def _cache(s: Row) -> str:
    read = s["cache_read_tokens"] or 0
    total = read + (s["input_tokens"] or 0) + (s["cache_write_tokens"] or 0)
    return f"{round(100 * read / total)}%" if total else "-"


def _si(value: int | None) -> str:
    if not value:
        return "0"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1000:
        return f"{round(value / 1000)}k"
    return str(value)


def _duration(delta: timedelta) -> str:
    seconds = max(int(delta.total_seconds()), 0)
    hours, rest = divmod(seconds, 3600)
    minutes = rest // 60
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m"
    return f"{seconds}s"


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _parse(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value or "")
    except ValueError:
        return None


def _local(value: str | None) -> datetime | None:
    moment = _parse(value)
    return moment.astimezone() if moment else None
