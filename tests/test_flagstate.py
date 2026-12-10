"""Pure flag-state reconstruction and collector coverage (ADR 0003 section 4)."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from claude_growthbook_watcher.diff import MISSING, diff_states
from claude_growthbook_watcher.flagstate import coverage, state_at
from claude_growthbook_watcher.store import Event, Store
from claude_growthbook_watcher.times import utc_iso

# ADR reading: `state_at(current: dict, events_after: Sequence[Event]) -> dict` is the ADR's
# `state_at(current, events_after_T)`: it returns a new dict (the input is not mutated) and sorts
# the events by id itself, so the caller may pass them in any order.
# ADR reading: `coverage(ts: str, runs: Sequence[Mapping]) -> str` takes a utc_iso timestamp and
# the `collector_runs` rows as mappings (keys started_at, alive_at, startup_flag_events), in any
# order, and returns one of before_log / observed / gap_quiet / gap_changed / down.
# ADR reading: a gap is "quiet" only when the next run's startup_flag_events is 0; NULL (the run
# crashed before recording it) is not evidence of quiet, so it reads as gap_changed.
# ADR reading: the observed window is inclusive at both ends. The 120 s grace after `alive_at`
# applies to the latest run only (its next heartbeat may just be late); a run that has a later
# run is observed only up to its own `alive_at`, and unknown time is never observed.


def ev(id, key, old, new, ts="2026-12-10T07:00:00.000000+00:00"):
    return Event(
        id=id, ts=ts, source="flags", key=key, old=old, new=new,
        cc_version=None, fetched_at=None, attribution="server", detail=None,
    )  # fmt: skip


class TestStateAt:
    def test_no_later_events_is_the_current_state(self):
        assert state_at({"flags.a": 1}, []) == {"flags.a": 1}

    def test_undoes_a_change(self):
        assert state_at({"flags.a": 2}, [ev(5, "flags.a", 1, 2)]) == {"flags.a": 1}

    def test_undoes_an_addition_by_deleting_the_key(self):
        assert state_at({"flags.a": 1, "flags.b": 2}, [ev(5, "flags.b", MISSING, 2)]) == {
            "flags.a": 1
        }

    def test_undoes_a_removal_by_restoring_the_old_value(self):
        assert state_at({"flags.a": 1}, [ev(5, "flags.b", False, MISSING)]) == {
            "flags.a": 1,
            "flags.b": False,
        }

    def test_null_and_absent_stay_distinct(self):
        # old=None means the key existed with the value null; old=MISSING means it did not exist.
        current = {"flags.x": True, "flags.y": True}
        events = [ev(5, "flags.x", None, True), ev(6, "flags.y", MISSING, True)]
        before = state_at(current, events)
        assert before == {"flags.x": None}
        assert "flags.y" not in before

    def test_falsy_values_are_restored_not_dropped(self):
        events = [ev(1, "flags.a", 0, 1), ev(2, "flags.b", False, True), ev(3, "flags.c", [], [1])]
        assert state_at({"flags.a": 1, "flags.b": True, "flags.c": [1]}, events) == {
            "flags.a": 0,
            "flags.b": False,
            "flags.c": [],
        }

    def test_several_changes_to_one_key_are_undone_newest_first(self):
        events = [ev(1, "flags.a", 0, 1), ev(2, "flags.a", 1, 2), ev(3, "flags.a", 2, 3)]
        assert state_at({"flags.a": 3}, events) == {"flags.a": 0}

    def test_events_may_arrive_in_any_order(self):
        events = [ev(1, "flags.a", 0, 1), ev(2, "flags.a", 1, 2), ev(3, "flags.a", 2, 3)]
        assert state_at({"flags.a": 3}, list(reversed(events))) == {"flags.a": 0}
        assert state_at({"flags.a": 3}, [events[1], events[2], events[0]]) == {"flags.a": 0}

    def test_a_key_added_then_removed_is_absent_before_and_after(self):
        events = [ev(1, "flags.t", MISSING, 1), ev(2, "flags.t", 1, MISSING)]
        assert state_at({}, events) == {}

    def test_a_key_removed_then_added_back_with_another_value(self):
        events = [ev(1, "flags.t", 5, MISSING), ev(2, "flags.t", MISSING, 9)]
        assert state_at({"flags.t": 9}, events) == {"flags.t": 5}

    def test_does_not_mutate_its_input(self):
        current = {"flags.a": 2}
        state_at(current, [ev(5, "flags.a", 1, 2)])
        assert current == {"flags.a": 2}


class TestRoundTripThroughTheStore:
    """Replay from the baseline forward, recording the state after every pass; then every
    watermark must be reproduced from the final state alone."""

    @pytest.fixture
    def history(self, tmp_path):
        base = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
        states = [
            {"flags.a": False, "flags.n": None, "flags.l": [1, 2]},  # baseline
            {"flags.a": True, "flags.n": None, "flags.l": [1, 2], "flags.new": 1},
            {"flags.a": True, "flags.n": 3, "flags.l": [], "flags.new": 1},  # null -> 3
            {"flags.a": True, "flags.l": [], "flags.new": 1},  # flags.n removed
            {"flags.a": True, "flags.n": None, "flags.l": [], "flags.new": 2},  # n re-added
            {"flags.a": False, "flags.n": None, "flags.l": [9]},  # new removed, a restored
            {"flags.a": False, "flags.n": None, "flags.l": [9], "flags.new": 1},  # back again
        ]
        store = Store(tmp_path / "cgw.db")
        store.commit("flags", states[0], [], ts=utc_iso(base))
        marks = {0: states[0]}  # watermark -> the state in effect
        for i, (old, new) in enumerate(zip(states, states[1:], strict=False), start=1):
            ts = utc_iso(base + timedelta(minutes=i))
            # The restored-backup case: the fetch time goes backwards on pass 5.
            fetched = "2026-12-09T00:00:00+00:00" if i == 5 else f"2026-12-10T06:0{i}:00+00:00"
            store.commit(
                "flags", new, diff_states(old, new), ts=ts,
                attribution="server" if i != 5 else "unknown", fetched_at=fetched,
            )  # fmt: skip
            marks[store.latest_event_id()] = new
        yield store, states, marks
        store.close()

    def test_every_watermark_is_reproduced_from_the_current_state(self, history):
        store, states, marks = history
        current = store.load_state("flags")
        assert current == states[-1]
        for wm, expected in marks.items():
            later = [e for e in store.query_events(source="flags") if e.id > wm]
            assert state_at(current, later) == expected, f"watermark {wm}"

    def test_replaying_forward_from_the_baseline_reproduces_the_current_state(self, history):
        store, states, _ = history
        events = sorted(store.query_events(source="flags"), key=lambda e: e.id)
        replay = dict(states[0])
        for e in events:
            if e.new is MISSING:
                replay.pop(e.key, None)
            else:
                replay[e.key] = e.new
        assert replay == store.load_state("flags")

    def test_the_baseline_is_watermark_zero(self, history):
        store, states, _ = history
        everything = store.query_events(source="flags")
        assert state_at(store.load_state("flags"), everything) == states[0]


T0 = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)


def run(start, alive, startup=0):
    return {
        "started_at": utc_iso(T0 + timedelta(seconds=start)),
        "alive_at": utc_iso(T0 + timedelta(seconds=alive)),
        "startup_flag_events": startup,
    }


def at(seconds, micro=0):
    return utc_iso(T0 + timedelta(seconds=seconds, microseconds=micro))


class TestCoverage:
    def test_before_the_first_run_is_before_log(self):
        assert coverage(at(-1), [run(0, 600)]) == "before_log"

    def test_no_runs_at_all_is_before_log(self):
        assert coverage(at(0), []) == "before_log"

    def test_exactly_at_a_run_start_is_observed(self):
        assert coverage(at(0), [run(0, 600)]) == "observed"

    def test_just_before_a_run_start_is_before_log(self):
        assert coverage(at(0, -1), [run(0, 600)]) == "before_log"

    def test_exactly_at_alive_at_is_observed(self):
        assert coverage(at(600), [run(0, 600)]) == "observed"

    def test_alive_at_plus_120_seconds_is_still_observed(self):
        assert coverage(at(720), [run(0, 600)]) == "observed"

    def test_one_microsecond_past_the_grace_is_down(self):
        assert coverage(at(720, 1), [run(0, 600)]) == "down"

    def test_a_run_with_no_heartbeat_yet_covers_its_first_two_minutes(self):
        fresh = run(0, 0)  # alive_at == started_at on insert
        assert coverage(at(0), [fresh]) == "observed"
        assert coverage(at(120), [fresh]) == "observed"
        assert coverage(at(121), [fresh]) == "down"

    def test_a_gap_before_a_quiet_restart_is_gap_quiet(self):
        runs = [run(0, 600), run(2000, 2600, startup=0)]
        assert coverage(at(1000), runs) == "gap_quiet"

    def test_a_gap_before_a_restart_that_found_changes_is_gap_changed(self):
        runs = [run(0, 600), run(2000, 2600, startup=3)]
        assert coverage(at(1000), runs) == "gap_changed"

    def test_a_next_run_that_never_recorded_its_startup_count_is_not_quiet(self):
        runs = [run(0, 600), run(2000, 2600, startup=None)]
        assert coverage(at(1000), runs) == "gap_changed"

    def test_the_gap_edges(self):
        runs = [run(0, 600), run(2000, 2600, startup=0)]
        assert coverage(at(600), runs) == "observed"
        assert coverage(at(600, 1), runs) == "gap_quiet"
        assert coverage(at(720), runs) == "gap_quiet"
        assert coverage(at(2000, -1), runs) == "gap_quiet"
        assert coverage(at(2000), runs) == "observed"

    def test_a_crashed_run_with_a_stale_alive_at(self):
        # Run 1 died at ~600 (alive_at never advanced); run 2 began at 5000 and found changes.
        runs = [run(0, 600), run(5000, 5100, startup=2)]
        assert coverage(at(600), runs) == "observed"
        assert coverage(at(650), runs) == "gap_changed"  # no grace once a later run exists
        assert coverage(at(3000), runs) == "gap_changed"
        assert coverage(at(5050), runs) == "observed"

    def test_after_the_last_run_is_down(self):
        runs = [run(0, 600), run(2000, 2600)]
        assert coverage(at(9999), runs) == "down"

    def test_three_runs_judge_each_gap_by_its_own_next_run(self):
        runs = [run(0, 100), run(1000, 1100, startup=0), run(3000, 3100, startup=1)]
        assert coverage(at(500), runs) == "gap_quiet"
        assert coverage(at(2000), runs) == "gap_changed"

    def test_runs_may_be_given_in_any_order(self):
        runs = [run(2000, 2600, startup=0), run(0, 600)]
        assert coverage(at(1000), runs) == "gap_quiet"

    def test_a_restart_soon_after_a_crash_still_has_a_gap_back_to_the_last_heartbeat(self):
        runs = [run(0, 600), run(650, 700, startup=5)]
        assert coverage(at(600), runs) == "observed"
        assert coverage(at(640), runs) == "gap_changed"
        assert coverage(at(680), runs) == "observed"

    def test_the_grace_belongs_to_the_latest_run_only(self):
        runs = [run(0, 600), run(2000, 2600)]
        assert coverage(at(700), runs) == "gap_quiet"
        assert coverage(at(2720), runs) == "observed"
        assert coverage(at(2720, 1), runs) == "down"

    def test_works_with_json_round_tripped_rows(self):
        rows = json.loads(json.dumps([run(0, 600)]))
        assert coverage(at(10), rows) == "observed"
