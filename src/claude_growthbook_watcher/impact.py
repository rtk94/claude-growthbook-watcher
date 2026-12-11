"""`cgw impact`: group server changes, mark suspect groups, compare requests around a change.

ADR 0007. Pure: the caller supplies decoded rows and request samples.

Stage 1 (Decisions 1, 2). A group is one fetch's co-changing keys; no verdict is ever per flag
inside a multi-key group. A group is `suspect` when it is large, or when it mostly undoes another
group of the same client kind nearby in time. Both look like an account switch, not a rollout, and
nothing recorded the account (#26). The thresholds are guesses from one log.

Stage 2 (Decisions 3 to 5). `compare` sets requests before a change against requests after it
within (model, effort, main-or-subagent) strata, with a bootstrap interval that resamples
sessions, since requests in one session are not independent. `assess` judges the whole group
against placebo comparisons taken where nothing changed: the group's largest standardised shift
must beat the same statistic in every placebo, which keeps many cells from making noise look real.
"""

import math
import random
import statistics
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final, Literal

from .diff import MISSING, Change, values_equal

#: A group with at least this many keys is suspect.
SUSPECT_MIN_KEYS: Final = 20
#: Another group of the same client kind this close in time can be the one this group reverses.
REVERSAL_WINDOW: Final = timedelta(days=7)
#: Share of the keys two groups both changed that must be exact swaps.
REVERSAL_SHARE: Final = 0.5
#: Fewer shared keys than this is a flip-flop, not evidence of a switch.
REVERSAL_MIN_OVERLAP: Final = 3

#: A stratum needs this many requests with a value on each side (ADR 0007 Decision 3).
MIN_N: Final = 30
#: ... spread over at least this many sessions, or the session bootstrap has nothing to resample.
MIN_SESSIONS: Final = 3
RESAMPLES: Final = 1000
CONFIDENCE: Final = 0.95
SEED: Final = 0
#: A placebo cell may not have more sessions on a side than the real one. With more, its bootstrap
#: standard deviation is less biased low, so its z is smaller and the real group beats it too
#: easily; with fewer it is conservative. scripts/impact_null_sim.py: 44% false positives at 3 real
#: vs 20 placebo sessions, 19% at 4 vs 6, 8% at equal counts.
#: Beating every one of k exchangeable placebos has chance 1/(k+1) under no effect: 9 gives 10%.
MIN_PLACEBOS: Final = 9

type GroupId = tuple[str, str, str]


@dataclass(frozen=True)
class ServerChange:
    """One `client_flag_changes` row with status `server`, values decoded (`MISSING` = absent)."""

    ts: str
    kind: str
    version: str
    prev_ts: str
    key: str
    old: Any
    new: Any


@dataclass(frozen=True)
class ChangeGroup:
    """The keys one client profile's fetch changed together."""

    ts: str
    kind: str
    version: str
    prev_ts: str
    changes: tuple[Change, ...]

    @property
    def id(self) -> GroupId:
        return (self.ts, self.kind, self.version)


def group_changes(rows: Iterable[ServerChange]) -> list[ChangeGroup]:
    """Group rows by `(ts, kind, version)`, oldest first, keys sorted within each group."""
    by_id: dict[GroupId, list[ServerChange]] = {}
    for r in rows:
        by_id.setdefault((r.ts, r.kind, r.version), []).append(r)
    groups = []
    for (ts, kind, version), members in sorted(by_id.items()):
        changes = tuple(
            Change(key=m.key, old=m.old, new=m.new, kind=_kind_of(m.old, m.new))
            for m in sorted(members, key=lambda m: m.key)
        )
        groups.append(ChangeGroup(ts, kind, version, members[0].prev_ts, changes))
    return groups


def suspect_reasons(
    groups: Collection[ChangeGroup],
    *,
    min_keys: int = SUSPECT_MIN_KEYS,
    window: timedelta = REVERSAL_WINDOW,
    share: float = REVERSAL_SHARE,
    min_overlap: int = REVERSAL_MIN_OVERLAP,
) -> Mapping[GroupId, tuple[str, ...]]:
    """Why each suspect group is suspect: `size` and/or `reversal`, in that order.

    Groups that are not suspect are absent from the result.
    """
    by_kind: dict[str, list[tuple[datetime, ChangeGroup]]] = {}
    for g in groups:
        by_kind.setdefault(g.kind, []).append((datetime.fromisoformat(g.ts), g))
    for members in by_kind.values():
        members.sort(key=lambda m: m[0])

    result: dict[GroupId, tuple[str, ...]] = {}
    for members in by_kind.values():
        times = [t for t, _ in members]
        for t, g in members:
            reasons = []
            if len(g.changes) >= min_keys:
                reasons.append("size")
            lo, hi = bisect_left(times, t - window), bisect_right(times, t + window)
            near = (other for _, other in members[lo:hi] if other.id != g.id)
            if any(_reverses(g, other, share, min_overlap) for other in near):
                reasons.append("reversal")
            if reasons:
                result[g.id] = tuple(reasons)
    return result


def _kind_of(old: Any, new: Any) -> Any:
    if old is MISSING:
        return "added"
    return "removed" if new is MISSING else "changed"


def _reverses(a: ChangeGroup, b: ChangeGroup, share: float, min_overlap: int) -> bool:
    """True when at least `share` of the keys both groups changed went back, exactly."""
    theirs = {c.key: c for c in b.changes}
    shared = [(c, theirs[c.key]) for c in a.changes if c.key in theirs]
    if len(shared) < min_overlap:
        return False
    swapped = sum(
        values_equal(mine.old, other.new) and values_equal(mine.new, other.old)
        for mine, other in shared
    )
    return swapped / len(shared) >= share


# --- stage 2: stratified comparison ------------------------------------------------------------


@dataclass(frozen=True)
class Metric:
    """A per-request number to compare. `share` metrics are 0/1 indicators, compared as means."""

    name: str
    share: bool = False


@dataclass(frozen=True)
class Sample:
    """One request: where it came from, and its metric values (`None` = not recorded)."""

    session_id: str
    model: str
    effort: str | None
    subagent: bool
    session_start: str
    values: Mapping[str, float | None]
    ts: str = ""  # the request's own time; only placebo splits use it


@dataclass(frozen=True)
class Stratum:
    model: str
    effort: str | None
    subagent: bool

    @property
    def sort_key(self) -> tuple[str, str, bool]:
        return (self.model, self.effort or "", self.subagent)


@dataclass(frozen=True)
class StratumCount:
    stratum: Stratum
    n_before: int
    n_after: int
    sessions_before: int
    sessions_after: int


@dataclass(frozen=True)
class Cell:
    """One metric in one stratum: `delta` is after minus before, with its bootstrap interval.

    `z` is `|delta|` over the bootstrap standard deviation: the one scale on which cells with
    different units, and real and placebo comparisons, can be set against each other.
    """

    stratum: Stratum
    metric: str
    n_before: int
    n_after: int
    sessions_before: int
    sessions_after: int
    delta: float
    lo: float
    hi: float
    z: float


@dataclass(frozen=True)
class Comparison:
    usable: tuple[StratumCount, ...]
    insufficient: tuple[StratumCount, ...]
    cells: tuple[Cell, ...]


def compare(
    before: Sequence[Sample],
    after: Sequence[Sample],
    metrics: Sequence[Metric],
    *,
    min_n: int = MIN_N,
    min_sessions: int = MIN_SESSIONS,
    resamples: int = RESAMPLES,
    seed: int = SEED,
    after_started_after: str | None = None,
) -> Comparison:
    """Compare each metric within each stratum, never pooled.

    `after_started_after` (a `utc_iso` time) drops after-samples from sessions that started
    earlier, for when running sessions may not pick up a change (ADR 0007 fact 4). The result
    does not depend on input order; the same `seed` gives the same intervals.
    """
    if after_started_after is not None:
        after = [x for x in after if x.session_start >= after_started_after]
    left, right = _by_stratum(before), _by_stratum(after)
    rng = random.Random(seed)
    usable: list[StratumCount] = []
    insufficient: list[StratumCount] = []
    cells: list[Cell] = []
    for stratum in sorted(left.keys() | right.keys(), key=lambda s: s.sort_key):
        b, a = left.get(stratum, []), right.get(stratum, [])
        count = StratumCount(
            stratum, len(b), len(a), len({x.session_id for x in b}), len({x.session_id for x in a})
        )
        if (
            min(count.n_before, count.n_after) < min_n
            or min(count.sessions_before, count.sessions_after) < min_sessions
        ):
            insufficient.append(count)
            continue
        usable.append(count)
        for metric in metrics:
            cell = _cell(stratum, metric, b, a, min_n, min_sessions, resamples, rng)
            if cell is not None:
                cells.append(cell)
    return Comparison(tuple(usable), tuple(insufficient), tuple(cells))


Status = Literal["shifted", "unchecked", "no_evidence"]
Verdict = Literal["shifted", "unchecked", "no_evidence", "insufficient"]


@dataclass(frozen=True)
class CellVerdict:
    cell: Cell
    status: Status


@dataclass(frozen=True)
class Assessment:
    """`placebo_groups` is how many placebos covered every cell; `placebo_max` their largest z."""

    verdict: Verdict
    comparison: Comparison
    cells: tuple[CellVerdict, ...]
    placebo_groups: int
    placebo_max: float | None


def assess(real: Comparison, placebos: Sequence[Comparison]) -> Assessment:
    """Judge a group's comparison against `placebos`: comparisons where nothing changed.

    The group statistic is the largest `z` over its cells. A placebo counts only if it has every
    cell of the group (same stratum and metric), none with more sessions
    than the real cell on a side, and is not an exact copy of one already counted. Its statistic
    is the largest `z` over those same cells, so both sides take a maximum over the same number of
    cells. A cell is `shifted` when its interval excludes zero and its `z` beats the largest
    placebo statistic, with at least `MIN_PLACEBOS` placebos; a clear shift that beats fewer is
    `unchecked`. Beating every one of k exchangeable placebos has chance 1/(k+1) under no effect,
    whatever the cell count. Placebos must also not share requests with each other or with the
    real comparison: this function cannot see that, so the caller must ensure it (stage 3).
    Placebo samples must be filtered like the real ones (e.g. the session-start cutoff).
    """
    mine = {(c.stratum, c.metric): c for c in real.cells}
    stats = []
    for p in dict.fromkeys(p.cells for p in placebos):  # an identical comparison counts once
        theirs = {(c.stratum, c.metric): c for c in p}
        if mine and mine.keys() <= theirs.keys() and all(_alike(mine[k], theirs[k]) for k in mine):
            stats.append(max(theirs[k].z for k in mine))
    biggest = max(stats) if stats else None
    cells = tuple(CellVerdict(c, _status(c, len(stats), biggest)) for c in real.cells)
    statuses = {v.status for v in cells}
    verdict: Verdict
    if "shifted" in statuses:
        verdict = "shifted"
    elif "unchecked" in statuses:
        verdict = "unchecked"
    elif cells:
        verdict = "no_evidence"
    else:
        verdict = "insufficient"
    return Assessment(verdict, real, cells, len(stats), biggest)


def _alike(real: Cell, placebo: Cell) -> bool:
    """A placebo cell is comparable if it does not have more sessions than the real one."""
    return (
        placebo.sessions_before <= real.sessions_before
        and placebo.sessions_after <= real.sessions_after
    )


def _status(cell: Cell, placebos: int, biggest: float | None) -> Status:
    if not (cell.lo > 0 or cell.hi < 0):
        return "no_evidence"
    if biggest is not None and cell.z <= biggest:
        return "no_evidence"
    return "shifted" if placebos >= MIN_PLACEBOS else "unchecked"


def _by_stratum(samples: Iterable[Sample]) -> dict[Stratum, list[Sample]]:
    out: dict[Stratum, list[Sample]] = defaultdict(list)
    for x in samples:
        out[Stratum(x.model, x.effort, x.subagent)].append(x)
    return out


def _per_session(samples: Iterable[Sample], name: str) -> dict[str, list[float]]:
    out: dict[str, list[float]] = defaultdict(list)
    for x in samples:
        value = x.values.get(name)
        if value is not None:
            out[x.session_id].append(value)
    return out


def _cell(
    stratum: Stratum,
    metric: Metric,
    before: list[Sample],
    after: list[Sample],
    min_n: int,
    min_sessions: int,
    resamples: int,
    rng: random.Random,
) -> Cell | None:
    b, a = _per_session(before, metric.name), _per_session(after, metric.name)
    n_b, n_a = sum(map(len, b.values())), sum(map(len, a.values()))
    if min(n_b, n_a) < min_n or min(len(b), len(a)) < min_sessions:
        return None
    stat: Callable[[list[float]], float] = statistics.fmean if metric.share else statistics.median
    delta = stat(_flat(a, sorted(a))) - stat(_flat(b, sorted(b)))
    lo, hi, sd = _bootstrap(b, a, stat, resamples, rng)
    z = 0.0 if delta == 0 else (abs(delta) / sd if sd > 0 else math.inf)
    return Cell(stratum, metric.name, n_b, n_a, len(b), len(a), delta, lo, hi, z)


def _flat(by_session: dict[str, list[float]], ids: Iterable[str]) -> list[float]:
    return [v for sid in ids for v in by_session[sid]]


def _bootstrap(
    b: dict[str, list[float]],
    a: dict[str, list[float]],
    stat: Callable[[list[float]], float],
    resamples: int,
    rng: random.Random,
) -> tuple[float, float, float]:
    """Percentile interval and standard deviation of the difference, resampling whole sessions."""
    b_ids, a_ids = sorted(b), sorted(a)
    deltas = sorted(
        stat(_flat(a, rng.choices(a_ids, k=len(a_ids))))
        - stat(_flat(b, rng.choices(b_ids, k=len(b_ids))))
        for _ in range(resamples)
    )
    tail = (1 - CONFIDENCE) / 2
    lo = deltas[int(resamples * tail)]
    hi = deltas[math.ceil(resamples * (1 - tail)) - 1]
    return lo, hi, statistics.stdev(deltas)
