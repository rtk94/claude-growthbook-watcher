"""`cgw impact`, stage 1: group server changes and mark groups that may be account switches.

ADR 0007, Decisions 1 and 2. Pure: the caller supplies decoded rows of `client_flag_changes`
with status `server`. A group is one fetch's co-changing keys; no verdict is ever per flag inside
a multi-key group. A group is `suspect` when it is large, or when it mostly undoes another group
of the same client kind nearby in time. Both look like an account switch, not a rollout, and
nothing recorded the account (#26). The thresholds are guesses from one log.
"""

from bisect import bisect_left, bisect_right
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from .diff import MISSING, Change, values_equal

#: A group with at least this many keys is suspect.
SUSPECT_MIN_KEYS: Final = 20
#: Another group of the same client kind this close in time can be the one this group reverses.
REVERSAL_WINDOW: Final = timedelta(days=7)
#: Share of the keys two groups both changed that must be exact swaps.
REVERSAL_SHARE: Final = 0.5
#: Fewer shared keys than this is a flip-flop, not evidence of a switch.
REVERSAL_MIN_OVERLAP: Final = 3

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
