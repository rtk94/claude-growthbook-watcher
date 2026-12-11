"""`cgw impact`, stage 3: read the groups, request samples and placebo splits from the database.

ADR 0007. All SQL for the command lives here; the statistics stay in `impact.py`. Read-only.

A request belongs to the *state* of its client's flag set, named by `client_state_ts`: the time
of the pass that established that state. A pass that changed nothing does not start a new state,
so requests after it still carry the older name. A real change compares the state before it with
the state after it. A placebo cannot do that (it changed nothing), so it splits one state in two
at a no-change pass and compares the halves.
"""

import json
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from .diff import MISSING
from .impact import ChangeGroup, Metric, Sample, ServerChange, group_changes
from .store import Store

#: A change is judged against at most this many placebos, the nearest in time to it. More placebos
#: only make `shifted` harder to reach (chance 1/(k+1)); the nearest also drift least.
MAX_PLACEBOS: Final = 30


def decode(text: str | None) -> Any:
    """`events` and `client_flag_changes` store an absent key as SQL NULL, JSON `null` as text."""
    return MISSING if text is None else json.loads(text)


def load_groups(store: Store, *, kind: str | None = None) -> list[ChangeGroup]:
    """Every `server` change group, oldest first, optionally of one client kind."""
    where = "WHERE status = 'server'" + (" AND kind = ?" if kind else "")
    rows = store.rows(
        "SELECT ts, kind, version, prev_ts, key, old_json, new_json FROM client_flag_changes "
        f"{where} ORDER BY ts, kind, version, key",
        [kind] if kind else [],
    )
    return group_changes(
        ServerChange(r["ts"], r["kind"], r["version"], r["prev_ts"], r["key"],
                     decode(r["old_json"]), decode(r["new_json"]))
        for r in rows
    )  # fmt: skip


def state_of(store: Store, pass_ts: str) -> str | None:
    """The state a flag pass belongs to, or None if `pass_ts` is not an assigned pass."""
    rows = store.rows("SELECT state_ts FROM flag_writers WHERE ts = ?", [pass_ts])
    return rows[0]["state_ts"] if rows else None


@dataclass(frozen=True)
class Loaded:
    """Request samples by `(cc_version, state_ts)`, oldest first, and the stop reasons seen."""

    by_state: dict[tuple[str, str], list[Sample]]
    stop_reasons: tuple[str, ...]


_SAMPLES = """
SELECT r.session_id, r.agent_id, r.ts, r.model, r.effort, r.stop_reason, r.cc_version,
       r.client_state_ts, r.input_tokens, r.cache_read_tokens, r.output_tokens,
       r.thinking_tokens, COALESCE(tc.n, 0) AS tool_calls, ss.started AS session_start
FROM requests_flagged r
LEFT JOIN (SELECT message_id, COUNT(*) AS n FROM tool_calls GROUP BY message_id) tc
       ON tc.message_id = r.message_id
LEFT JOIN (SELECT session_id, MIN(ts) AS started FROM (
               SELECT session_id, ts FROM requests UNION ALL SELECT session_id, ts FROM marks)
           GROUP BY session_id) ss
       ON ss.session_id = r.session_id
WHERE r.client_kind = ? AND r.cc_version IS NOT NULL AND r.client_state_ts IS NOT NULL
  AND r.client_coverage IN ('observed', 'gap_quiet')
ORDER BY r.ts, r.message_id
"""


def load_samples(store: Store, kind: str) -> Loaded:
    """Requests of one client kind whose flag state is known (ADR 0006 `observed`/`gap_quiet`)."""
    rows = store.rows(_SAMPLES, [kind])
    reasons = tuple(sorted({r["stop_reason"] for r in rows if r["stop_reason"]}))
    by_state: dict[tuple[str, str], list[Sample]] = defaultdict(list)
    for r in rows:
        values: dict[str, float | None] = {
            "output_tokens": r["output_tokens"],
            "thinking_tokens": r["thinking_tokens"],
            "tool_calls": r["tool_calls"],
            "cache_read_share": _share(r["cache_read_tokens"], r["input_tokens"]),
        }
        for reason in reasons:
            stop = r["stop_reason"]
            values[f"stop:{reason}"] = None if stop is None else float(stop == reason)
        by_state[(r["cc_version"], r["client_state_ts"])].append(
            Sample(
                r["session_id"],
                r["model"],
                r["effort"],
                r["agent_id"] is not None,
                r["session_start"],
                values,
                ts=r["ts"],
            )  # fmt: skip
        )
    return Loaded(dict(by_state), reasons)


def _share(cache_read: int | None, fresh: int | None) -> float | None:
    if cache_read is None or fresh is None or cache_read + fresh == 0:
        return None
    return cache_read / (cache_read + fresh)


def impact_metrics(stop_reasons: Collection[str]) -> list[Metric]:
    """The metrics of ADR 0007 Decision 4, one share per stop reason seen."""
    return [
        Metric("output_tokens"),
        Metric("thinking_tokens"),
        Metric("tool_calls"),
        Metric("cache_read_share"),
        *(Metric(f"stop:{r}", share=True) for r in sorted(stop_reasons)),
    ]


def load_zero_change_passes(store: Store, kind: str) -> dict[tuple[str, str], list[str]]:
    """Passes that changed nothing for their own profile, by `(version, state_ts)`."""
    rows = store.rows(
        "SELECT ts, version, state_ts FROM flag_writers WHERE kind = ? AND status = 'assigned' "
        "AND changes = 0 AND state_ts IS NOT NULL ORDER BY ts",
        [kind],
    )
    out: dict[tuple[str, str], list[str]] = defaultdict(list)
    for r in rows:
        out[(r["version"], r["state_ts"])].append(r["ts"])
    return dict(out)


@dataclass(frozen=True)
class Placebo:
    """One state of one profile split at a no-change pass: nothing changed between the halves."""

    state: str
    split_ts: str
    before: tuple[Sample, ...]
    after: tuple[Sample, ...]


def split_placebos(
    by_state: Mapping[tuple[str, str], list[Sample]],
    zero_passes: Mapping[tuple[str, str], list[str]],
    *,
    exclude_states: Collection[str],
    version: str,
) -> list[Placebo]:
    """At most one placebo per state of `version`, so that no two share a request.

    The split is the no-change pass that leaves the two halves closest in size. States named in
    `exclude_states` (the real change's own) and splits with an empty half are skipped.
    """
    found = []
    for (v, state), passes in sorted(zero_passes.items()):
        samples = by_state.get((v, state))
        if v != version or state in exclude_states or not samples:
            continue
        samples = sorted(samples, key=lambda x: x.ts)
        times = [x.ts for x in samples]
        best_at: int | None = None
        best_split = ""
        for split in passes:
            at = bisect_left(times, split)  # requests before the split come first
            if at == 0 or at == len(samples):
                continue  # one half would be empty
            if best_at is None or abs(len(samples) - 2 * at) < abs(len(samples) - 2 * best_at):
                best_at, best_split = at, split
        if best_at is not None:
            found.append(
                Placebo(state, best_split, tuple(samples[:best_at]), tuple(samples[best_at:]))
            )
    return found


def nearest(placebos: Sequence[Placebo], ts: str, limit: int = MAX_PLACEBOS) -> list[Placebo]:
    """The `limit` placebos whose split lies closest in time to `ts`, oldest first."""
    at = datetime.fromisoformat(ts)
    ranked = sorted(
        placebos, key=lambda p: (abs(datetime.fromisoformat(p.split_ts) - at), p.split_ts)
    )
    return sorted(ranked[:limit], key=lambda p: p.split_ts)
