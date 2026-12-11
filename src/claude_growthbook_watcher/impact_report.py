"""`cgw impact`: judge each server flag change by the requests around it, and print the verdicts.

ADR 0007 Decisions 2, 5 and 6. Read-only. The statistics are in `impact.py` and the SQL in
`impact_data.py`; this module walks the groups, picks the placebos and formats the result.
Times are stored as UTC and shown in local time, as in `report.py`.
"""

import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatchcase

from .diff import MISSING
from .impact import (
    MIN_N,
    MIN_PLACEBOS,
    RESAMPLES,
    Assessment,
    ChangeGroup,
    Comparison,
    Sample,
    Stratum,
    StratumCount,
    assess,
    compare,
    suspect_reasons,
)
from .impact_data import (
    Placebo,
    impact_metrics,
    load_groups,
    load_samples,
    load_zero_change_passes,
    nearest,
    split_placebos,
    state_of,
)
from .store import Store

#: Placebos only supply `z`, whose scale does not depend on the resample count (ADR Decision 5).
PLACEBO_RESAMPLES = 200
HEADER = (
    "cgw impact: requests before and after each server flag change. Observational: a verdict "
    "is evidence about this log, not a cause."
)
_ORDER = ("shifted", "unchecked", "no_evidence", "insufficient", "suspect")
_KEYS_SHOWN = 10


@dataclass(frozen=True)
class Side:
    n: int
    sessions: int


@dataclass(frozen=True)
class GroupResult:
    group: ChangeGroup
    suspect: tuple[str, ...]
    before: Side
    after: Side
    comparison: Comparison | None
    assessment: Assessment | None
    placebos_offered: int

    @property
    def verdict(self) -> str:
        if self.assessment is None:
            return "suspect"
        return self.assessment.verdict


def analyse(
    store: Store,
    *,
    kind: str = "cli",
    key_glob: str | None = None,
    since: str | None = None,
    min_n: int = MIN_N,
    include_suspect: bool = False,
    new_sessions_only: bool = False,
    resamples: int = RESAMPLES,
    placebo_resamples: int = PLACEBO_RESAMPLES,
) -> list[GroupResult]:
    """One result per server change group of `kind`, oldest first.

    Suspect groups are judged over every group of the kind; `since` and `key_glob` only choose
    which are shown. With `new_sessions_only`, after-requests from sessions that started before
    the change are dropped, on the real comparison and on every placebo (ADR fact 4).
    """
    groups = load_groups(store, kind=kind)
    reasons = suspect_reasons(groups)
    shown = [
        g
        for g in groups
        if (since is None or g.ts >= since)
        and (key_glob is None or any(fnmatchcase(c.key, key_glob) for c in g.changes))
    ]
    if not shown:
        return []
    loaded = load_samples(store, kind)
    zero = load_zero_change_passes(store, kind)
    metrics = impact_metrics(loaded.stop_reasons)
    placebo_cache: dict[tuple[str, str, str], Comparison] = {}
    all_splits: dict[str, list[Placebo]] = {}
    results = []
    for g in shown:
        before_state, after_state = state_of(store, g.prev_ts), state_of(store, g.ts)
        before = loaded.by_state.get((g.version, before_state), []) if before_state else []
        after = loaded.by_state.get((g.version, after_state), []) if after_state else []
        if new_sessions_only:
            after = _started_after(after, g.ts)
        why = reasons.get(g.id, ())
        sides = (_side(before), _side(after))
        if why and not include_suspect:
            results.append(GroupResult(g, why, *sides, None, None, 0))
            continue
        real = compare(before, after, metrics, min_n=min_n, resamples=resamples)
        if g.version not in all_splits:  # one split per state, whichever change asks
            all_splits[g.version] = split_placebos(
                loaded.by_state, zero, exclude_states=(), version=g.version
            )
        own = {before_state, after_state}
        splits = nearest([p for p in all_splits[g.version] if p.state not in own], g.ts)
        placebos = []
        for p in splits:
            key = (g.version, p.state, p.split_ts)
            if key not in placebo_cache:
                late = _started_after(p.after, p.split_ts) if new_sessions_only else p.after
                placebo_cache[key] = compare(
                    list(p.before), list(late), metrics, min_n=min_n, resamples=placebo_resamples
                )
            placebos.append(placebo_cache[key])
        results.append(GroupResult(g, why, *sides, real, assess(real, placebos), len(splits)))
    return results


def _started_after(samples: Sequence[Sample], ts: str) -> list[Sample]:
    """Requests from sessions that began at or after `ts` (ADR 0007 fact 4)."""
    return [x for x in samples if x.session_start >= ts]


def _side(samples: Sequence[Sample]) -> Side:
    return Side(len(samples), len({x.session_id for x in samples}))


def render(results: Sequence[GroupResult], *, verbose: bool = False) -> list[str]:
    lines = [HEADER]
    if not results:
        return [*lines, "no server changes"]
    day = None
    for r in results:
        when = _local(r.group.ts)
        heading = f"{when:%Y-%m-%d (%A)}" if when else "unknown date"
        if heading != day:
            day = heading
            lines += ["", heading]
        lines += _block(r, when, verbose=verbose)
    counts = Counter(r.verdict for r in results)
    summary = ", ".join(f"{counts[v]} {v}" for v in _ORDER if counts[v])
    lines += ["", f"{_count(len(results), 'group')}: {summary}"]
    return lines


def _block(r: GroupResult, when: datetime | None, *, verbose: bool) -> list[str]:
    g = r.group
    clock = f"{when:%H:%M}" if when else "??:??"
    verdict = f"suspect ({', '.join(r.suspect)})" if r.assessment is None else r.verdict
    line = (
        f"  {clock}  {g.kind} {g.version}  {_count(len(g.changes), 'key')}  {verdict}  "
        f"before {r.before.n} req / {r.before.sessions} sess, "
        f"after {r.after.n} req / {r.after.sessions} sess"
    )
    if r.assessment is not None:
        usable, skipped = (
            len(r.assessment.comparison.usable),
            len(r.assessment.comparison.insufficient),
        )
        line += f"; strata {usable} used, {skipped} too thin"
        line += f"; placebos {r.assessment.placebo_groups}/{r.placebos_offered}"
    out = [line]
    if verbose:
        out += _detail(r)
    return out


def _detail(r: GroupResult) -> list[str]:
    out = []
    for c in r.group.changes[:_KEYS_SHOWN]:
        out.append(f"      {c.key}: {_show(c.old)} -> {_show(c.new)}")
    if len(r.group.changes) > _KEYS_SHOWN:
        out.append(f"      ... and {len(r.group.changes) - _KEYS_SHOWN} more keys")
    a = r.assessment
    if a is None:
        return out
    for s in a.comparison.usable:
        out.append(f"      stratum {_name(s.stratum)}: {_counts(s)}")
    for s in a.comparison.insufficient:
        out.append(f"      too thin {_name(s.stratum)}: {_counts(s)}")
    for v in a.cells:
        c = v.cell
        out.append(
            f"      {c.metric} [{_name(c.stratum)}] {c.delta:+.4g} ({c.lo:+.4g} to {c.hi:+.4g}), "
            f"z {c.z:.1f}: {v.status}"
        )
    top = "none" if a.placebo_max is None else f"largest z {a.placebo_max:.1f}"
    out.append(
        f"      placebos: {a.placebo_groups} counted of {r.placebos_offered} offered "
        f"({top}); need {MIN_PLACEBOS} to call a shift `shifted`"
    )
    return out


def _counts(s: StratumCount) -> str:
    return (
        f"before {s.n_before} req / {s.sessions_before} sess, "
        f"after {s.n_after} req / {s.sessions_after} sess"
    )


def _name(s: Stratum) -> str:
    return f"{s.model}/{s.effort or 'no effort'}/{'subagent' if s.subagent else 'main'}"


def _show(value: object) -> str:
    text = "(absent)" if value is MISSING else json.dumps(value, default=str)
    return text if len(text) <= 40 else text[:37] + "..."


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _local(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value).astimezone()
    except ValueError:
        return None
