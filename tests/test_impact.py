"""`cgw impact` stage 1: group server changes and mark groups that may be account switches.

ADR 0007, Decisions 1 and 2. Everything is synthetic, with invented key names.
"""

from datetime import UTC, datetime, timedelta

from claude_growthbook_watcher.diff import MISSING
from claude_growthbook_watcher.impact import (
    REVERSAL_MIN_OVERLAP,
    REVERSAL_SHARE,
    REVERSAL_WINDOW,
    SUSPECT_MIN_KEYS,
    ServerChange,
    group_changes,
    suspect_reasons,
)
from claude_growthbook_watcher.times import utc_iso

T0 = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
V = "2.1.341"
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def row(at, key, old, new, *, kind="cli", version=V, prev=None):
    prev = prev or at - HOUR
    return ServerChange(utc_iso(at), kind, version, utc_iso(prev), key, old, new)


def burst(at, n, *, kind="cli", version=V, prefix="k"):
    return [
        row(at, f"flags.{prefix}{i:02d}", False, True, kind=kind, version=version) for i in range(n)
    ]


def flip(at, keys, *, reverse=False, kind="cli", version=V):
    old, new = (True, False) if reverse else (False, True)
    return [row(at, k, old, new, kind=kind, version=version) for k in keys]


def ids(groups):
    return [g.id for g in groups]


def test_constants_match_the_adr():
    assert SUSPECT_MIN_KEYS == 20
    assert timedelta(days=7) == REVERSAL_WINDOW
    assert REVERSAL_SHARE == 0.5
    assert REVERSAL_MIN_OVERLAP == 3


# --- group_changes -----------------------------------------------------------------------------


def test_no_rows_no_groups():
    assert group_changes([]) == []


def test_one_fetch_is_one_group_with_its_prev_ts():
    rows = burst(T0, 3)
    (group,) = group_changes(rows)
    assert group.ts == utc_iso(T0)
    assert group.prev_ts == utc_iso(T0 - HOUR)
    assert (group.kind, group.version) == ("cli", V)
    assert [c.key for c in group.changes] == ["flags.k00", "flags.k01", "flags.k02"]
    assert group.changes[0].old is False and group.changes[0].new is True


def test_same_instant_different_clients_are_separate_groups():
    rows = burst(T0, 2, kind="cli") + burst(T0, 2, kind="desktop", version="2.1.335")
    groups = group_changes(rows)
    assert sorted(g.kind for g in groups) == ["cli", "desktop"]
    assert all(len(g.changes) == 2 for g in groups)


def test_same_instant_different_versions_are_separate_groups():
    rows = burst(T0, 1, version="2.1.341") + burst(T0, 1, version="2.1.345")
    assert len(group_changes(rows)) == 2


def test_groups_are_ordered_by_time_whatever_the_input_order():
    late, early = T0 + 2 * HOUR, T0
    groups = group_changes(burst(late, 1) + burst(early, 1))
    assert [g.ts for g in groups] == [utc_iso(early), utc_iso(late)]


def test_absent_old_and_new_survive_as_missing():
    (group,) = group_changes(
        [row(T0, "flags.added", MISSING, True), row(T0, "flags.gone", 1, MISSING)]
    )
    by_key = {c.key: c for c in group.changes}
    assert by_key["flags.added"].old is MISSING
    assert by_key["flags.gone"].new is MISSING


# --- size rule ---------------------------------------------------------------------------------


def test_group_below_the_size_threshold_is_not_suspect():
    groups = group_changes(burst(T0, SUSPECT_MIN_KEYS - 1))
    assert suspect_reasons(groups) == {}


def test_group_at_the_size_threshold_is_suspect():
    groups = group_changes(burst(T0, SUSPECT_MIN_KEYS))
    assert suspect_reasons(groups) == {groups[0].id: ("size",)}


def test_single_key_group_is_never_suspect():
    assert suspect_reasons(group_changes(burst(T0, 1))) == {}


# --- reversal rule -----------------------------------------------------------------------------

KEYS = [f"flags.r{i}" for i in range(4)]


def test_a_group_and_its_exact_reversal_are_both_suspect():
    first, second = T0, T0 + 6 * HOUR
    groups = group_changes(flip(first, KEYS) + flip(second, KEYS, reverse=True))
    assert suspect_reasons(groups) == {g.id: ("reversal",) for g in groups}


def test_the_same_change_repeated_is_not_a_reversal():
    groups = group_changes(flip(T0, KEYS) + flip(T0 + 6 * HOUR, KEYS))
    assert suspect_reasons(groups) == {}


def test_reversal_needs_the_other_group_inside_the_window():
    inside = T0 + REVERSAL_WINDOW
    outside = T0 + REVERSAL_WINDOW + timedelta(seconds=1)
    # Both groups must be marked at exactly the window: each edge is inclusive on its own.
    at_edge = group_changes(flip(T0, KEYS) + flip(inside, KEYS, reverse=True))
    assert suspect_reasons(at_edge) == {g.id: ("reversal",) for g in at_edge}
    assert not suspect_reasons(group_changes(flip(T0, KEYS) + flip(outside, KEYS, reverse=True)))


def test_reversal_only_counts_the_same_client_kind():
    rows = flip(T0, KEYS, kind="cli") + flip(T0 + HOUR, KEYS, reverse=True, kind="desktop")
    assert suspect_reasons(group_changes(rows)) == {}


def test_reversal_across_versions_of_one_kind_counts():
    rows = flip(T0, KEYS, version="2.1.341")
    rows += flip(T0 + HOUR, KEYS, reverse=True, version="2.1.345")
    assert len(suspect_reasons(group_changes(rows))) == 2


def test_overlap_below_the_minimum_is_not_a_reversal():
    few = KEYS[: REVERSAL_MIN_OVERLAP - 1]
    rows = flip(T0, few) + flip(T0 + HOUR, few, reverse=True)
    assert suspect_reasons(group_changes(rows)) == {}


def test_overlap_at_the_minimum_counts():
    some = KEYS[:REVERSAL_MIN_OVERLAP]
    rows = flip(T0, some) + flip(T0 + HOUR, some, reverse=True)
    assert len(suspect_reasons(group_changes(rows))) == 2


def test_half_of_the_overlap_reversed_is_enough_less_is_not():
    keys = [f"flags.h{i}" for i in range(4)]
    first = flip(T0, keys)
    # 2 of the 4 shared keys reversed, the other 2 moved the same way again.
    half = flip(T0 + HOUR, keys[:2], reverse=True) + flip(T0 + HOUR, keys[2:])
    assert len(suspect_reasons(group_changes(first + half))) == 2
    # 1 of 4.
    quarter = flip(T0 + HOUR, keys[:1], reverse=True) + flip(T0 + HOUR, keys[1:])
    assert suspect_reasons(group_changes(first + quarter)) == {}


def test_keys_that_changed_in_only_one_group_do_not_dilute_the_share():
    shared = KEYS[:3]
    first = flip(T0, shared) + flip(T0, [f"flags.only_a{i}" for i in range(10)])
    second = flip(T0 + HOUR, shared, reverse=True)
    second += flip(T0 + HOUR, [f"flags.only_b{i}" for i in range(10)])
    assert len(suspect_reasons(group_changes(first + second))) == 2


def test_reversal_is_type_strict_and_handles_absent_keys():
    keys = ["flags.a", "flags.b", "flags.c"]
    added = [row(T0, k, MISSING, True) for k in keys]
    removed = [row(T0 + HOUR, k, True, MISSING) for k in keys]
    assert len(suspect_reasons(group_changes(added + removed))) == 2
    # False -> True then True -> 0 passes a loose `==` check (0 == False): not a reversal.
    up = [row(T0, k, False, True) for k in keys]
    to_zero = [row(T0 + HOUR, k, True, 0) for k in keys]
    assert suspect_reasons(group_changes(up + to_zero)) == {}


def test_both_reasons_are_listed_size_first():
    keys = [f"flags.s{i}" for i in range(SUSPECT_MIN_KEYS)]
    groups = group_changes(flip(T0, keys) + flip(T0 + HOUR, keys, reverse=True))
    assert all(r == ("size", "reversal") for r in suspect_reasons(groups).values())


# --- the live shape ----------------------------------------------------------------------------


def test_live_shape_a_42_key_and_a_29_key_group_with_15_of_16_shared_keys_reversed():
    shared = [f"flags.live{i:02d}" for i in range(16)]
    a_only = [f"flags.a_only{i:02d}" for i in range(26)]  # 16 + 26 = 42
    b_only = [f"flags.b_only{i:02d}" for i in range(13)]  # 16 + 13 = 29
    big = flip(T0, shared + a_only)
    # One shared key moves the same way again; the other 15 go back.
    back = flip(T0 + 31 * HOUR, shared[:15], reverse=True) + flip(T0 + 31 * HOUR, shared[15:])
    back += flip(T0 + 31 * HOUR, b_only)
    groups = group_changes(big + back)
    reasons = suspect_reasons(groups)
    assert [len(g.changes) for g in groups] == [42, 29]
    assert reasons[groups[0].id] == ("size", "reversal")
    assert reasons[groups[1].id] == ("size", "reversal")


def test_an_ordinary_run_of_small_distinct_groups_is_clean():
    rows = []
    for i in range(6):
        rows += flip(T0 + i * DAY, [f"flags.n{i}_{j}" for j in range(3)])
    assert suspect_reasons(group_changes(rows)) == {}
