"""Name the writer of every flag-cache pass: a profile of client kind and version (ADR 0006).

Every Claude Code client writes its own full flag set into the shared cache, so a pass is
classified by its post-state, never by the diff the stored events show. Pure: the caller supplies
the passes, the session starts and the request activity.
"""

from bisect import bisect_left, bisect_right
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Final

from .clients import Client
from .diff import MISSING, Change, diff_states, values_equal


class _Expect:
    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return self.name


#: Signature expectations: the key exists / does not exist, whatever its value.
PRESENT: Final = _Expect("PRESENT")
ABSENT: Final = _Expect("ABSENT")


@dataclass(frozen=True)
class SignatureKey:
    key: str
    cli: Any
    desktop: Any


SIGNATURE: tuple[SignatureKey, ...] = (
    SignatureKey("experiment.tengu_cowork_chrome_automode_default.experimentId", ABSENT, PRESENT),
    SignatureKey("experiment.tengu_vast_fog.experimentId", PRESENT, ABSENT),
    SignatureKey("flags.tengu_toasty_breeze.enabled", True, False),
    SignatureKey("flags.tengu_nifty_lemur.enabled", True, False),
    SignatureKey("flags.tengu_amber_moleskin.200000.sdk", PRESENT, ABSENT),
    SignatureKey("flags.tengu_auto_mode_config.modelByMainModel.claude-opus-5-5", PRESENT, ABSENT),
    SignatureKey("flags.tengu_mossy_lake", "on", "off"),
    SignatureKey("flags.tengu_swirling_spark", "on", "off"),
    SignatureKey("flags.tengu_sunny_locket.mode", "compact", "compact_on_return"),
    SignatureKey("flags.tengu_wobbly_petal.sdkHosts", False, True),
    SignatureKey("flags.bot_protected_tengu_velvet_harbor", True, False),
    SignatureKey("flags.tengu_quiet_dolphin", True, False),
)

#: What only a headless run (``claude -p``, entrypoint ``sdk-cli``) has (issue #47). It also gets 9
#: of Desktop's 12 votes above, so this table is read first.
HEADLESS_SIGNATURE: Mapping[str, Any] = {
    "experiment.tengu_cowork_chrome_automode_default.experimentId": ABSENT,
    "flags.bot_protected_tengu_velvet_harbor": True,
    "flags.tengu_cobalt_plinth_whin": False,
    "flags.tengu_drifting_valley": False,
    "flags.tengu_encapsulated_sphinx": False,
    "flags.tengu_joyful_otter": False,
    "flags.tengu_lantern_spool": False,
    "flags.tengu_sepia_moth": False,
    "flags.tengu_sunny_locket.mode": "off",
    "flags.tengu_virtual_gosling": False,
    "flags.tengu_wiggly_crystal": False,
}

ENTRYPOINT_KINDS: Mapping[str, str] = {
    "cli": "cli",
    "claude-desktop": "desktop",
    "sdk-cli": "headless",
}
LAUNCH_WINDOW = timedelta(minutes=5)
#: A headless run has its prompt at once, so its first record falls next to its pass, on either side
#: (observed: 0.5 s before to 3.1 s after).
HEADLESS_LAUNCH_WINDOW = timedelta(seconds=10)
FLAP_WINDOW = timedelta(minutes=10)
RECENT_PROFILE = timedelta(hours=24)
NEAREST_MARGIN = 2

_KINDS = ("cli", "desktop")  # the columns of ``SIGNATURE``


@dataclass(frozen=True)
class KindVote:
    kind: str | None
    votes: Mapping[str, int]


@dataclass(frozen=True)
class FlagPass:
    ts: str
    watermark: int
    changes: Sequence[Change]
    clients: tuple[Client, ...] | None


@dataclass(frozen=True)
class SessionStart:
    kind: str
    first_ts: datetime
    version: str


@dataclass(frozen=True)
class Activity:
    kind: str
    ts: datetime
    version: str


@dataclass(frozen=True)
class ProfileChange:
    key: str
    old: Any
    new: Any
    status: str  # server | flap


@dataclass(frozen=True)
class Writer:
    ts: str
    watermark: int
    status: str  # assigned | ambiguous_kind | ambiguous_version | not_a_fetch
    kind: str | None
    version: str | None
    how: str | None
    votes: str
    prev_ts: str | None
    state_ts: str | None
    changes: tuple[ProfileChange, ...] | None


def tracked(state: Mapping[str, Any]) -> dict[str, Any]:
    """The part of a flat state that a client's flag set is made of."""
    return {k: v for k, v in state.items() if k.startswith(("flags.", "experiment."))}


def _matches(state: Mapping[str, Any], key: str, expected: Any) -> bool:
    if expected is PRESENT:
        return key in state
    if expected is ABSENT:
        return key not in state
    return key in state and values_equal(state[key], expected)


def vote_kind(state: Mapping[str, Any], signature: Sequence[SignatureKey] = SIGNATURE) -> KindVote:
    """The kind whose flag set ``state`` is, or ``None`` when the signatures do not settle it.

    A headless set needs 3/4 of its own table, and must not also read as the CLI's. From 1/3 up to
    that, a set that reads as Desktop's is ambiguous: a decaying table must not quietly turn
    headless runs back into Desktop. One that reads as the CLI's stays the CLI's, because a real
    headless set is far from that. ``votes`` names ``headless`` only when that table had a say.
    """
    two_way = _vote_two_way(state, signature)
    n = len(HEADLESS_SIGNATURE)
    headless = sum(_matches(state, key, want) for key, want in HEADLESS_SIGNATURE.items())
    full = headless * 4 >= 3 * n
    if headless * 3 < n or (two_way.kind == "cli" and not full):
        return two_way
    kind = "headless" if full and two_way.kind != "cli" else None
    return KindVote(kind, {**two_way.votes, "headless": headless})


def _vote_two_way(state: Mapping[str, Any], signature: Sequence[SignatureKey]) -> KindVote:
    votes = {
        kind: sum(_matches(state, e.key, getattr(e, kind)) for e in signature) for kind in _KINDS
    }
    n = len(signature)
    need, other_max = -(-2 * n // 3), n // 6
    for kind, other in (("cli", "desktop"), ("desktop", "cli")):
        if votes[kind] >= need and votes[other] <= other_max:
            return KindVote(kind, votes)
    return KindVote(None, votes)


def _distance(a: Mapping[str, Any], b: Mapping[str, Any]) -> int:
    return len(diff_states(tracked(a), tracked(b)))


def _diff_keys(old: Mapping[str, Any], new: Mapping[str, Any], keys: set[str]) -> list[Change]:
    """``diff_states`` restricted to ``keys``: all that can differ when only they were touched."""
    return diff_states({k: old[k] for k in keys if k in old}, {k: new[k] for k in keys if k in new})


class _Timeline[T]:
    """Items grouped by kind and sorted by time, so a window is two bisects instead of a scan."""

    def __init__(self, items: Sequence[T], when: Callable[[T], datetime]) -> None:
        by_kind: dict[str, list[T]] = {}
        for item in sorted(items, key=when):  # stable: equal times keep their input order
            by_kind.setdefault(item.kind, []).append(item)  # type: ignore[attr-defined]
        self._items = by_kind
        self._keys = {k: [when(i) for i in v] for k, v in by_kind.items()}

    def window(
        self, kind: str, lo: datetime | None, hi: datetime, *, lo_open: bool = False
    ) -> Sequence[T]:
        """Items of ``kind`` with ``lo <= time <= hi`` (``lo < time`` when ``lo_open``)."""
        keys = self._keys.get(kind, [])
        start = 0
        if lo is not None:
            start = bisect_right(keys, lo) if lo_open else bisect_left(keys, lo)
        return self._items.get(kind, [])[start : bisect_right(keys, hi)]


def _timeline[T](
    items: "Sequence[T] | _Timeline[T]", when: Callable[[T], datetime]
) -> "_Timeline[T]":
    return items if isinstance(items, _Timeline) else _Timeline(items, when)


def resolve_version(
    kind: str,
    ts: datetime,
    post: Mapping[str, Any],
    *,
    clients: tuple[Client, ...] | None,
    launches: "Sequence[SessionStart] | _Timeline[SessionStart]",
    activity: "Sequence[Activity] | _Timeline[Activity]",
    last_version: str | None,
    last_pass: datetime | None,
    profiles: Mapping[tuple[str, str], tuple[datetime, Mapping[str, Any]]],
    drift: Mapping[tuple[str, str], set[str]] | None = None,
) -> tuple[str | None, str]:
    """The version of ``kind`` that wrote the pass at ``ts``, and which rule decided it.

    ``drift`` (optional) maps a profile to the tracked keys that changed since its state was
    taken; the distance then only looks at those instead of at the whole cache.
    """
    starts = _timeline(launches, lambda s: s.first_ts)
    seen_activity = _timeline(activity, lambda a: a.ts)
    if kind == "headless":
        near = starts.window(kind, ts - HEADLESS_LAUNCH_WINDOW, ts + HEADLESS_LAUNCH_WINDOW)
        if near:
            return min(near, key=lambda s: abs(s.first_ts - ts)).version, "launch"
    else:
        launched = {s.version for s in starts.window(kind, ts, ts + LAUNCH_WINDOW, lo_open=True)}
        if len(launched) == 1:
            return launched.pop(), "launch"
    # An unknown version (`cli ?`) could be the writer, so it blocks a single known answer.
    running = {c.version for c in clients or () if c.kind == kind}
    if len(running) == 1 and None not in running:
        return running.pop(), "running"

    if last_version is None:
        recent = seen_activity.window(kind, ts - RECENT_PROFILE, ts)
        if not recent:
            return None, "ambiguous"
        # The first of the latest-timed requests, as ``max`` over the input order would pick.
        newest = recent[-1].ts
        return next(a for a in recent if a.ts == newest).version, "only"

    candidates = {last_version}
    candidates |= {
        a.version for a in seen_activity.window(kind, last_pass, ts + LAUNCH_WINDOW, lo_open=True)
    }
    candidates |= {
        v for (k, v), (seen, _) in profiles.items() if k == kind and ts - seen <= RECENT_PROFILE
    }
    if len(candidates) == 1:
        return last_version, "only"

    def distance(v: str) -> int:
        state = profiles[(kind, v)][1]
        if drift is not None and (kind, v) in drift:
            return len(_diff_keys(state, post, drift[(kind, v)]))
        return _distance(post, state)

    stateful = sorted((distance(v), v) for v in candidates if (kind, v) in profiles)
    stateless = len(candidates) - len(stateful)
    if not stateful:
        return None, "ambiguous"
    best, version = stateful[0]
    ok = best == 0 if stateless else True
    if len(stateful) > 1:
        ok = ok and best * NEAREST_MARGIN < stateful[1][0]
    return (version, "nearest") if ok else (None, "ambiguous")


def _is_fetch(p: FlagPass) -> bool:
    return any(c.key.startswith(("flags.", "experiment.")) for c in p.changes)


def assign_writers(
    baseline_ts: str,
    baseline: Mapping[str, Any],
    passes: Sequence[FlagPass],
    *,
    sessions: Sequence[SessionStart],
    activity: Sequence[Activity],
    signature: Sequence[SignatureKey] = SIGNATURE,
    baseline_row: bool = True,
) -> list[Writer]:
    """Replay the log forward: one :class:`Writer` for the baseline, then one per pass.

    ``baseline_row=False`` leaves the baseline's own row out (its time collided with a pass or
    was unknown) but still starts the replay from the ``baseline`` cache. The cache is rolled
    forward in place, so memory holds the cache and each profile's last state, not one per pass.
    """
    entries = [FlagPass(baseline_ts, 0, (), None)] if baseline_row else []
    entries += passes
    cache = dict(baseline)
    launches = _Timeline(sessions, lambda s: s.first_ts)
    requests = _Timeline(activity, lambda a: a.ts)

    # profile -> (ts of its latest pass, its post-state, state_ts, ts text)
    profiles: dict[tuple[str, str], tuple[datetime, dict[str, Any], str, str]] = {}
    # profile -> tracked keys changed in the cache since its state was taken. Diffing a profile
    # against the cache then costs the size of the change, not of the whole cache.
    drift: dict[tuple[str, str], set[str]] = {}
    last: dict[str, tuple[str, datetime]] = {}  # kind -> (version, pass time) of the last assigned
    writers: list[Writer] = []
    # profile -> key -> (writer index, change index, time) of its latest unpaired change
    pending: dict[tuple[str, str], dict[str, tuple[int, int, datetime]]] = {}
    changes_of: dict[int, list[ProfileChange]] = {}

    for i, p in enumerate(entries):
        touched = set()
        for c in p.changes:
            if c.new is MISSING:
                cache.pop(c.key, None)
            else:
                cache[c.key] = c.new
            if c.key.startswith(("flags.", "experiment.")):
                touched.add(c.key)
        for moved in drift.values():
            moved |= touched
        post = cache
        when = datetime.fromisoformat(p.ts)
        if i > 0 and not _is_fetch(p):
            writers.append(Writer(p.ts, p.watermark, "not_a_fetch", None, None, None, "",
                                  None, None, None))  # fmt: skip
            continue
        vote = vote_kind(post, signature)
        votes = " ".join(f"{k}={n}" for k, n in vote.votes.items())
        if vote.kind is None:
            writers.append(Writer(p.ts, p.watermark, "ambiguous_kind", None, None, None, votes,
                                  None, None, None))  # fmt: skip
            continue
        kind = vote.kind
        last_version, last_when = last.get(kind, (None, None))
        version, how = resolve_version(
            kind,
            when,
            post,
            clients=p.clients,
            launches=launches,
            activity=requests,
            last_version=last_version,
            last_pass=last_when,
            profiles={k: (v[0], v[1]) for k, v in profiles.items()},
            drift=drift,
        )
        if version is None:
            writers.append(Writer(p.ts, p.watermark, "ambiguous_version", kind, None, None, votes,
                                  None, None, None))  # fmt: skip
            continue
        key = (kind, version)
        prior = profiles.get(key)
        if prior is None:
            prev_ts, state_ts = None, p.ts
            now = tracked(post)
        else:
            prev_ts = prior[3]
            now = prior[1]
            diffs = _diff_keys(now, post, drift[key])
            for k in drift[key]:  # bring the profile's own state up to the cache, in place
                if k in post:
                    now[k] = post[k]
                else:
                    now.pop(k, None)
            found = [ProfileChange(c.key, c.old, c.new, "server") for c in diffs]
            state_ts = p.ts if diffs else prior[2]
            marks = pending.setdefault(key, {})
            for j, c in enumerate(found):
                earlier = marks.get(c.key)
                if (
                    earlier is not None
                    and when - earlier[2] <= FLAP_WINDOW
                    and values_equal(c.new, changes_of[earlier[0]][earlier[1]].old)
                ):
                    changes_of[earlier[0]][earlier[1]] = replace(
                        changes_of[earlier[0]][earlier[1]], status="flap"
                    )
                    # The pair stays marked, which is harmless: the value is now back at its
                    # old value, so no later change can restore it. Pairs are disjoint.
                    found[j] = replace(c, status="flap")
                else:
                    marks[c.key] = (i, j, when)
            changes_of[i] = found
        profiles[key] = (when, now, state_ts, p.ts)
        drift[key] = set()
        last[kind] = (version, when)
        writers.append(Writer(p.ts, p.watermark, "assigned", kind, version, how, votes,
                              prev_ts, state_ts, None if prior is None else ()))  # fmt: skip

    return [
        replace(w, changes=tuple(changes_of[i]))
        if w.status == "assigned" and w.changes is not None
        else w
        for i, w in enumerate(writers)
    ]
