"""Flag writes that undo another client's fetch are `client_switch`, not `server` (ADR 0004)."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from test_watch import FETCH_A, write_flags

from claude_growthbook_watcher.attribute import find_reversal
from claude_growthbook_watcher.clients import Client, ClientScan
from claude_growthbook_watcher.diff import Change, diff_states
from claude_growthbook_watcher.sources import resolve_sources
from claude_growthbook_watcher.store import Store
from claude_growthbook_watcher.watch import Collector

NOW = datetime(2026, 12, 10, 21, 43, 49, tzinfo=UTC)


@dataclass(frozen=True)
class Prior:
    """An earlier stored flag event, as `find_reversal` sees it."""

    id: int
    ts: str
    key: str
    old: Any
    new: Any


def prior_pass(first_id: int, when: datetime, changes: list[Change]) -> list[Prior]:
    return [
        Prior(first_id + i, when.isoformat(), c.key, c.old, c.new) for i, c in enumerate(changes)
    ]


def flags(**values: Any) -> dict[str, Any]:
    return {f"flags.{k}": v for k, v in values.items()}


# Desktop's set and the CLI's set, shaped like the real ones: some keys only in one, some values
# differing, and one list compared as a multiset.
CLI = flags(a=True, b=1, c="cli", d=[1, 2], e=False, only_cli=True)
DESKTOP = flags(a=False, b=2, c="desktop", d=[3], e=True, only_desktop={"x": 1})


class TestFindReversal:
    def test_a_pass_that_undoes_an_earlier_one_is_a_reversal(self):
        earlier = prior_pass(10, NOW - timedelta(minutes=22), diff_states(CLI, DESKTOP))
        reversal = find_reversal(diff_states(DESKTOP, CLI), earlier, NOW)
        assert reversal is not None
        assert reversal.keys == frozenset(CLI) | frozenset(DESKTOP)
        assert reversal.first_id == 10
        assert reversal.ts == (NOW - timedelta(minutes=22)).isoformat()

    def test_the_detail_names_the_pass_and_the_counts(self):
        earlier = prior_pass(10, NOW - timedelta(minutes=22), diff_states(CLI, DESKTOP))
        changes = diff_states(DESKTOP, CLI)
        reversal = find_reversal(changes, earlier, NOW)
        assert reversal.detail == (
            f"reverses {len(changes)} of {len(changes)} changes from the pass at "
            f"{(NOW - timedelta(minutes=22)).isoformat()} (#10)"
        )

    def test_a_list_reordered_on_the_way_back_still_reverses(self):
        earlier = prior_pass(10, NOW - timedelta(hours=1), diff_states(CLI, DESKTOP))
        back = dict(CLI, **{"flags.d": [2, 1]})
        reversal = find_reversal(diff_states(DESKTOP, back), earlier, NOW)
        assert reversal is not None and "flags.d" in reversal.keys

    def test_repeating_an_earlier_pass_in_the_same_direction_is_not_a_reversal(self):
        earlier = prior_pass(10, NOW - timedelta(hours=1), diff_states(CLI, DESKTOP))
        assert find_reversal(diff_states(CLI, DESKTOP), earlier, NOW) is None

    def test_fewer_than_five_reversed_changes_is_not_enough(self):
        small_a, small_b = flags(a=True, b=1, c="x", d=0), flags(a=False, b=2, c="y", d=1)
        earlier = prior_pass(10, NOW - timedelta(hours=1), diff_states(small_a, small_b))
        assert find_reversal(diff_states(small_b, small_a), earlier, NOW) is None

    @pytest.mark.parametrize(("size", "found"), [(5, True), (4, False)])
    def test_five_reversed_changes_is_the_minimum(self, size, found):
        a = flags(**{f"k{i}": True for i in range(size)})
        b = flags(**{f"k{i}": False for i in range(size)})
        earlier = prior_pass(10, NOW - timedelta(hours=1), diff_states(a, b))
        assert (find_reversal(diff_states(b, a), earlier, NOW) is not None) is found

    def test_reversing_less_than_half_of_this_pass_is_not_enough(self):
        earlier = prior_pass(10, NOW - timedelta(hours=1), diff_states(CLI, DESKTOP))
        new_keys = flags(**{f"n{i}": True for i in range(len(CLI) + len(DESKTOP))})
        changes = diff_states(DESKTOP, CLI | new_keys)
        assert find_reversal(changes, earlier, NOW) is None

    def test_exactly_half_is_enough(self):
        earlier = prior_pass(10, NOW - timedelta(hours=1), diff_states(CLI, DESKTOP))
        reversed_count = len(diff_states(DESKTOP, CLI))
        new_keys = flags(**{f"n{i}": True for i in range(reversed_count)})
        reversal = find_reversal(diff_states(DESKTOP, CLI | new_keys), earlier, NOW)
        assert reversal is not None
        assert not any(key.startswith("flags.n") for key in reversal.keys)

    def test_a_pass_older_than_six_hours_is_ignored(self):
        earlier = prior_pass(10, NOW - timedelta(hours=6, seconds=1), diff_states(CLI, DESKTOP))
        assert find_reversal(diff_states(DESKTOP, CLI), earlier, NOW) is None

    def test_the_pass_with_the_most_reversed_changes_wins(self):
        partial = {k: v for k, v in DESKTOP.items() if k != "flags.only_desktop"}
        older = prior_pass(10, NOW - timedelta(hours=2), diff_states(CLI, DESKTOP))
        newer = prior_pass(50, NOW - timedelta(hours=1), diff_states(CLI, CLI | partial))
        reversal = find_reversal(diff_states(DESKTOP, CLI), older + newer, NOW)
        assert reversal.first_id == 10

    def test_on_a_tie_the_newer_pass_wins_whatever_the_input_order(self):
        older = prior_pass(10, NOW - timedelta(hours=2), diff_states(CLI, DESKTOP))
        newer = prior_pass(50, NOW - timedelta(hours=1), diff_states(CLI, DESKTOP))
        for earlier in (older + newer, newer + older):
            assert find_reversal(diff_states(DESKTOP, CLI), earlier, NOW).first_id == 50

    def test_absent_and_null_are_not_confused(self):
        # Earlier: k went null -> "v". Now: k goes "v" -> absent. Not the way back: null != absent.
        earlier = prior_pass(
            10, NOW - timedelta(hours=1), diff_states(CLI | flags(k=None), DESKTOP | flags(k="v"))
        )
        reversal = find_reversal(diff_states(DESKTOP | flags(k="v"), CLI), earlier, NOW)
        assert reversal is not None and "flags.k" not in reversal.keys

    def test_no_earlier_passes_means_no_reversal(self):
        assert find_reversal(diff_states(DESKTOP, CLI), [], NOW) is None


def raw(state: dict[str, Any]) -> dict[str, Any]:
    """A flat test state back into the flag cache it would be extracted from."""
    return {key.removeprefix("flags."): value for key, value in state.items()}


class TestCollector:
    @pytest.fixture
    def home(self, tmp_path):
        (tmp_path / ".claude").mkdir()
        write_flags(tmp_path, raw(CLI), FETCH_A)
        return tmp_path

    @pytest.fixture
    def running(self):
        return [Client("cli", "2.1.341"), Client("desktop", "2.1.341")]

    @pytest.fixture
    def collector(self, home, tmp_path, running):
        store = Store(tmp_path / "cgw.db")
        yield Collector(
            store=store,
            sources=resolve_sources(home=home),
            home=home,
            clients=lambda: ClientScan(running),
        )
        store.close()

    def flip(self, collector, home, state, fetched):
        """Write a new flag cache, run one pass, and return the events that pass wrote."""
        before = collector.store.latest_event_id()
        write_flags(home, raw(state), fetched)
        collector.collect_all()
        return collector.store.query_events(after_id=before)

    def test_the_first_write_of_a_flip_stays_server(self, collector, home):
        collector.collect_all(startup=True)
        events = self.flip(collector, home, DESKTOP, FETCH_A + 1)
        assert {e.attribution for e in events} == {"server"}

    def test_the_write_that_undoes_it_is_a_client_switch(self, collector, home):
        collector.collect_all(startup=True)
        first = self.flip(collector, home, DESKTOP, FETCH_A + 1)
        events = self.flip(collector, home, CLI, FETCH_A + 2)
        assert {e.attribution for e in events} == {"client_switch"}
        first_id = min(e.id for e in first)
        assert all(f"(#{first_id})" in e.detail for e in events)

    def test_a_real_change_in_the_same_pass_stays_server(self, collector, home):
        collector.collect_all(startup=True)
        self.flip(collector, home, DESKTOP, FETCH_A + 1)
        events = self.flip(collector, home, CLI | flags(brand_new=True), FETCH_A + 2)
        by_key = {e.key: e.attribution for e in events}
        assert by_key.pop("flags.brand_new") == "server"
        assert set(by_key.values()) == {"client_switch"}

    def test_a_pass_of_only_switches_logs_no_remainder(self, collector, home, caplog):
        collector.collect_all(startup=True)
        self.flip(collector, home, DESKTOP, FETCH_A + 1)
        with caplog.at_level("INFO", logger="claude_growthbook_watcher.watch"):
            events = self.flip(collector, home, CLI, FETCH_A + 2)
        n = len(events)
        assert f"flags: {n} change(s), all attributed to client_switch" in caplog.text
        assert "the rest" not in caplog.text and "to server" not in caplog.text

    def test_a_mixed_pass_logs_both_counts(self, collector, home, caplog):
        collector.collect_all(startup=True)
        self.flip(collector, home, DESKTOP, FETCH_A + 1)
        with caplog.at_level("INFO", logger="claude_growthbook_watcher.watch"):
            events = self.flip(collector, home, CLI | flags(brand_new=True), FETCH_A + 2)
        n = len(events)
        assert f"flags: {n} change(s), {n - 1} attributed to client_switch, 1 to server" in (
            caplog.text
        )

    def test_every_flag_event_lists_the_clients_running(self, collector, home):
        collector.collect_all(startup=True)
        self.flip(collector, home, DESKTOP, FETCH_A + 1)
        self.flip(collector, home, CLI | flags(brand_new=True), FETCH_A + 2)
        details = [e.detail for e in collector.store.query_events()]
        assert details and all(d.endswith("clients: cli 2.1.341, desktop 2.1.341") for d in details)

    def test_a_switch_found_by_the_startup_pass_keeps_the_startup_note(self, collector, home):
        collector.collect_all(startup=True)
        self.flip(collector, home, DESKTOP, FETCH_A + 1)
        before = collector.store.latest_event_id()
        write_flags(home, raw(CLI), FETCH_A + 2)
        collector.collect_all(startup=True)  # as if the service restarted after the write
        events = collector.store.query_events(after_id=before)
        assert {e.attribution for e in events} == {"client_switch"}
        assert all("startup" in e.detail for e in events)

    def test_a_flip_without_a_new_fetch_time_is_left_unknown(self, collector, home):
        collector.collect_all(startup=True)
        self.flip(collector, home, DESKTOP, FETCH_A + 1)
        events = self.flip(collector, home, CLI, FETCH_A + 1)
        assert {e.attribution for e in events} == {"unknown"}

    def test_settings_events_do_not_list_clients(self, collector, home):
        from test_watch import write_settings

        write_settings(home, {"model": "claude-opus-4-8"})
        collector.collect_all(startup=True)
        write_settings(home, {"model": "opus"})
        collector.collect_all()
        (event,) = collector.store.query_events(source="settings")
        assert "clients:" not in (event.detail or "")
