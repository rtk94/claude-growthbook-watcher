"""Name the writer of every flag-cache pass: a profile of client kind and version (ADR 0006).

Every Claude Code client writes its own full flag set into the shared cache, so a pass is
classified by its post-state, never by the diff the stored events show. Pure: the caller supplies
the passes, the session starts and the request activity.
"""

from collections.abc import Mapping, Sequence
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

ENTRYPOINT_KINDS: Mapping[str, str] = {"cli": "cli", "claude-desktop": "desktop"}
LAUNCH_WINDOW = timedelta(minutes=5)
FLAP_WINDOW = timedelta(minutes=10)
RECENT_PROFILE = timedelta(hours=24)
NEAREST_MARGIN = 2

_KINDS = ("cli", "desktop")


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


def resolve_version(
    kind: str,
    ts: datetime,
    post: Mapping[str, Any],
    *,
    clients: tuple[Client, ...] | None,
    launches: Sequence[SessionStart],
    activity: Sequence[Activity],
    last_version: str | None,
    last_pass: datetime | None,
    profiles: Mapping[tuple[str, str], tuple[datetime, Mapping[str, Any]]],
) -> tuple[str | None, str]:
    """The version of ``kind`` that wrote the pass at ``ts``, and which rule decided it."""
    launched = {
        s.version for s in launches if s.kind == kind and ts < s.first_ts <= ts + LAUNCH_WINDOW
    }
    if len(launched) == 1:
        return launched.pop(), "launch"
    # An unknown version (`cli ?`) could be the writer, so it blocks a single known answer.
    running = {c.version for c in clients or () if c.kind == kind}
    if len(running) == 1 and None not in running:
        return running.pop(), "running"

    if last_version is None:
        recent = [a for a in activity if a.kind == kind and ts - RECENT_PROFILE <= a.ts <= ts]
        if not recent:
            return None, "ambiguous"
        return max(recent, key=lambda a: a.ts).version, "only"

    candidates = {last_version}
    candidates |= {
        a.version
        for a in activity
        if a.kind == kind and (last_pass is None or a.ts > last_pass) and a.ts <= ts + LAUNCH_WINDOW
    }
    candidates |= {
        v for (k, v), (seen, _) in profiles.items() if k == kind and ts - seen <= RECENT_PROFILE
    }
    if len(candidates) == 1:
        return last_version, "only"

    stateful = sorted(
        (_distance(post, profiles[(kind, v)][1]), v) for v in candidates if (kind, v) in profiles
    )
    stateless = len(candidates) - len(stateful)
    if not stateful:
        return None, "ambiguous"
    best, version = stateful[0]
    ok = best == 0 if stateless else True
    if len(stateful) > 1:
        ok = ok and best * NEAREST_MARGIN < stateful[1][0]
    return (version, "nearest") if ok else (None, "ambiguous")


def _post_states(baseline: Mapping[str, Any], passes: Sequence[FlagPass]) -> list[dict[str, Any]]:
    cache, out = dict(baseline), []
    for p in passes:
        for c in p.changes:
            if c.new is MISSING:
                cache.pop(c.key, None)
            else:
                cache[c.key] = c.new
        out.append(dict(cache))
    return out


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
) -> list[Writer]:
    """Replay the log forward: one :class:`Writer` for the baseline, then one per pass."""
    entries = [FlagPass(baseline_ts, 0, (), None), *passes]
    posts = [dict(baseline), *_post_states(baseline, passes)]

    # profile -> (ts of its latest pass, its post-state, state_ts, ts text)
    profiles: dict[tuple[str, str], tuple[datetime, dict[str, Any], str, str]] = {}
    last: dict[str, tuple[str, datetime]] = {}  # kind -> (version, pass time) of the last assigned
    writers: list[Writer] = []
    # profile -> key -> (writer index, change index, time) of its latest unpaired change
    pending: dict[tuple[str, str], dict[str, tuple[int, int, datetime]]] = {}
    changes_of: dict[int, list[ProfileChange]] = {}

    for i, (p, post) in enumerate(zip(entries, posts, strict=True)):
        when = datetime.fromisoformat(p.ts)
        if i > 0 and not _is_fetch(p):
            writers.append(Writer(p.ts, p.watermark, "not_a_fetch", None, None, None, "",
                                  None, None, None))  # fmt: skip
            continue
        vote = vote_kind(post, signature)
        votes = " ".join(f"{k}={vote.votes[k]}" for k in _KINDS)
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
            launches=sessions,
            activity=activity,
            last_version=last_version,
            last_pass=last_when,
            profiles={k: (v[0], v[1]) for k, v in profiles.items()},
        )
        if version is None:
            writers.append(Writer(p.ts, p.watermark, "ambiguous_version", kind, None, None, votes,
                                  None, None, None))  # fmt: skip
            continue
        key = (kind, version)
        now = tracked(post)
        prior = profiles.get(key)
        if prior is None:
            prev_ts, state_ts = None, p.ts
        else:
            prev_ts = prior[3]
            diffs = diff_states(prior[1], now)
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
        last[kind] = (version, when)
        writers.append(Writer(p.ts, p.watermark, "assigned", kind, version, how, votes,
                              prev_ts, state_ts, None if prior is None else ()))  # fmt: skip

    return [
        replace(w, changes=tuple(changes_of[i]))
        if w.status == "assigned" and w.changes is not None
        else w
        for i, w in enumerate(writers)
    ]
