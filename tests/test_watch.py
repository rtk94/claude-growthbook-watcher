"""The collector: one pass over a source, and the inotify loop around it."""

import json
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from claude_growthbook_watcher import watch as watch_module
from claude_growthbook_watcher.extract import FLAGS, SETTINGS
from claude_growthbook_watcher.sources import SourceUnavailable, resolve_sources
from claude_growthbook_watcher.store import Store
from claude_growthbook_watcher.watch import Collector, watch_loop

FETCH_A = 1796876718321
FETCH_B = 1796880000000


@pytest.fixture
def home(tmp_path):
    (tmp_path / ".claude").mkdir()
    write_flags(tmp_path, {"tengu_a": False}, FETCH_A)
    write_settings(tmp_path, {"model": "claude-opus-4-8"})
    return tmp_path


def write_flags(home: Path, flags: dict, fetched_at: int | None = FETCH_A) -> None:
    doc = {"cachedGrowthBookFeatures": flags, "cachedFeatureFlags": flags}
    if fetched_at is not None:
        doc["cachedGrowthBookFeaturesAt"] = fetched_at
    _atomic_write(home / ".claude.json", doc)


def write_settings(home: Path, settings: dict) -> None:
    _atomic_write(home / ".claude" / "settings.json", settings)


def _atomic_write(path: Path, doc: dict) -> None:
    """Write by rename, the way Claude Code does — which is why inotify watches the directory."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(doc))
    tmp.replace(path)


@pytest.fixture
def collector(home, tmp_path):
    store = Store(tmp_path / "cgw.db")
    yield Collector(store=store, sources=resolve_sources(home=home), home=home)
    store.close()


class TestFirstPass:
    def test_the_first_pass_records_a_baseline_without_events(self, collector):
        assert collector.collect_all(startup=True) == 0
        assert collector.store.query_events() == []
        assert collector.store.load_state(FLAGS)["flags.tengu_a"] is False

    def test_the_baseline_includes_settings(self, collector):
        collector.collect_all(startup=True)
        assert collector.store.load_state(SETTINGS) == {"model": "claude-opus-4-8"}


class TestFlagChanges:
    def test_a_flag_flip_with_a_new_fetch_time_is_attributed_to_the_server(self, collector, home):
        collector.collect_all(startup=True)
        write_flags(home, {"tengu_a": True}, FETCH_B)
        assert collector.collect_all() == 1
        (event,) = collector.store.query_events()
        assert (event.key, event.old, event.new) == ("flags.tengu_a", False, True)
        assert event.attribution == "server"
        assert event.fetched_at is not None
        assert event.cc_version is None  # no launcher symlink in this fake home

    def test_a_flag_flip_without_a_new_fetch_time_is_not_blamed_on_the_server(
        self, collector, home
    ):
        collector.collect_all(startup=True)
        write_flags(home, {"tengu_a": True}, FETCH_A)
        collector.collect_all()
        (event,) = collector.store.query_events()
        assert event.attribution == "unknown"

    def test_the_cc_version_is_recorded_when_the_launcher_is_present(self, collector, home):
        target = home / ".local" / "share" / "claude" / "versions" / "2.1.341"
        target.parent.mkdir(parents=True)
        target.write_text("")
        link = home / ".local" / "bin" / "claude"
        link.parent.mkdir(parents=True)
        link.symlink_to(target)
        collector.collect_all(startup=True)
        write_flags(home, {"tengu_a": True}, FETCH_B)
        collector.collect_all()
        assert collector.store.query_events()[0].cc_version == "2.1.341"

    def test_an_unchanged_file_writes_nothing(self, collector, home):
        collector.collect_all(startup=True)
        write_flags(home, {"tengu_a": False}, FETCH_B)  # only the fetch time moved
        assert collector.collect_all() == 0
        assert collector.store.query_events() == []

    def test_a_pass_with_no_tracked_change_is_logged(self, collector, home, caplog):
        """Otherwise a working watcher and a silent one look identical in the journal."""
        collector.collect_all(startup=True)
        write_flags(home, {"tengu_a": False}, FETCH_B)
        with caplog.at_level("DEBUG", logger="claude_growthbook_watcher.watch"):
            collector.collect_all()
        assert "no tracked change" in caplog.text


class TestSettingsChanges:
    def test_a_model_change_near_a_model_command_is_attributed_to_it(self, collector, home):
        collector.collect_all(startup=True)
        now = datetime.now(UTC)
        transcript = home / ".claude" / "projects" / "-home-user-p" / "s.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(
            json.dumps(
                {
                    "type": "user",
                    "timestamp": now.isoformat().replace("+00:00", "Z"),
                    "sessionId": "s1",
                    "message": {"content": "<command-name>/model</command-name>"},
                }
            )
            + "\n"
        )
        write_settings(home, {"model": "claude-opus-5"})
        collector.collect_all()
        (event,) = collector.store.query_events()
        assert event.key == "model"
        assert event.attribution == "command"
        assert "/model" in event.detail

    def test_an_unexplained_settings_change_is_unknown(self, collector, home):
        collector.collect_all(startup=True)
        write_settings(home, {"model": "claude-opus-5"})
        collector.collect_all()
        (event,) = collector.store.query_events()
        assert event.attribution == "unknown"


class TestRestartsAndEmptyState:
    def test_the_first_change_after_a_restart_is_judged_against_the_stored_fetch_time(
        self, home, tmp_path
    ):
        """A fresh process must not call every first change a server push."""
        with Store(tmp_path / "cgw.db") as store:
            first = Collector(store=store, sources=resolve_sources(home=home), home=home)
            first.collect_all(startup=True)
        write_flags(home, {"tengu_a": True}, FETCH_A)  # same fetch time: not a push
        with Store(tmp_path / "cgw.db") as store:
            second = Collector(store=store, sources=resolve_sources(home=home), home=home)
            second.collect_all()
            (event,) = store.query_events()
            assert event.attribution == "unknown"
            assert "without a new fetch time" in event.detail

    def test_a_real_push_after_a_restart_is_still_attributed_to_the_server(self, home, tmp_path):
        with Store(tmp_path / "cgw.db") as store:
            Collector(store=store, sources=resolve_sources(home=home), home=home).collect_all(
                startup=True
            )
        write_flags(home, {"tengu_a": True}, FETCH_B)
        with Store(tmp_path / "cgw.db") as store:
            Collector(store=store, sources=resolve_sources(home=home), home=home).collect_all()
            (event,) = store.query_events()
            assert event.attribution == "server"

    def test_a_fetch_time_seen_without_a_tracked_change_is_remembered(self, home, tmp_path):
        """Otherwise the next real change is compared against a stale fetch time."""
        with Store(tmp_path / "cgw.db") as store:
            collector = Collector(store=store, sources=resolve_sources(home=home), home=home)
            collector.collect_all(startup=True)
            write_flags(home, {"tengu_a": False}, FETCH_B)  # only the fetch time moved
            collector.collect_all()
            assert store.get_marker("fetched_ms.flags") == str(FETCH_B)

    def test_a_source_with_no_tracked_keys_still_records_its_first_change(self, tmp_path):
        """An empty tracked state is not the same as a source never seen."""
        home = tmp_path / "home"
        (home / ".claude").mkdir(parents=True)
        write_flags(home, {"tengu_a": False}, FETCH_A)
        write_settings(home, {"theme": "dark"})  # nothing tracked in here
        with Store(tmp_path / "cgw.db") as store:
            collector = Collector(store=store, sources=resolve_sources(home=home), home=home)
            collector.collect_all(startup=True)
            assert store.load_state(SETTINGS) == {}
            write_settings(home, {"theme": "dark", "model": "claude-opus-5"})
            assert collector.collect_all() == 1
            (event,) = store.query_events()
            assert (event.key, event.new) == ("model", "claude-opus-5")


class TestRobustness:
    def test_a_truncated_source_is_skipped_and_the_state_survives(self, collector, home):
        collector.collect_all(startup=True)
        before = collector.store.load_state(FLAGS)
        (home / ".claude.json").write_text('{"cachedGrowthBookFeatures": {"tengu_a"')
        assert collector.collect_all() == 0
        assert collector.store.load_state(FLAGS) == before
        assert collector.store.query_events() == []

    def test_a_malformed_flag_cache_does_not_wipe_the_state(self, collector, home):
        """The disaster case: 2,095 keys replaced by nothing would read as a mass withdrawal."""
        collector.collect_all(startup=True)
        before = collector.store.load_state(FLAGS)
        _atomic_write(home / ".claude.json", {"cachedGrowthBookFeatures": ["not", "an", "object"]})
        assert collector.collect_all() == 0
        assert collector.store.load_state(FLAGS) == before
        assert collector.store.query_events() == []

    def test_a_missing_settings_file_does_not_stop_the_flag_source(self, collector, home):
        collector.collect_all(startup=True)
        (home / ".claude" / "settings.json").unlink()
        write_flags(home, {"tengu_a": True}, FETCH_B)
        assert collector.collect_all() == 1

    def test_changes_found_at_startup_are_marked_as_a_gap(self, collector, home):
        collector.collect_all(startup=True)
        write_settings(home, {"model": "claude-opus-5"})  # while the service was down
        collector.collect_all(startup=True)
        (event,) = collector.store.query_events()
        assert event.attribution == "startup_gap"
        assert "startup" in event.detail


class TestWatchLoop:
    """The loop runs on the main thread, as it does under systemd: a sqlite connection belongs to
    the thread that made it, so the writes come from a helper thread instead."""

    @staticmethod
    def _writer(stop, work, *, settle=0.3, after=0.8):
        def run():
            time.sleep(settle)  # let the watches register
            work()
            time.sleep(after)  # let the debounce expire and the pass run
            stop.set()

        return threading.Thread(target=run)

    def test_an_atomic_rewrite_wakes_the_loop_and_is_recorded(self, collector, home):
        """End to end over real inotify: Claude Code replaces the file by rename."""
        collector.collect_all(startup=True)
        stop = threading.Event()
        writer = self._writer(stop, lambda: write_flags(home, {"tengu_a": True}, FETCH_B))
        writer.start()
        watch_loop(collector, debounce=0.05, stop=stop)
        writer.join(timeout=5)
        (event,) = collector.store.query_events()
        assert (event.key, event.new, event.attribution) == ("flags.tengu_a", True, "server")

    def test_a_settings_rewrite_through_a_symlink_is_seen(self, tmp_path):
        """~/.claude/settings.json is a symlink into a dotfiles repo; the watch must follow it."""
        home = tmp_path / "home"
        (home / ".claude").mkdir(parents=True)
        real = tmp_path / "config-repo" / "settings.json"
        real.parent.mkdir(parents=True)
        _atomic_write(real, {"model": "claude-opus-4-8"})
        (home / ".claude" / "settings.json").symlink_to(real)
        write_flags(home, {"tengu_a": False}, FETCH_A)
        with Store(tmp_path / "cgw.db") as store:
            collector = Collector(store=store, sources=resolve_sources(home=home), home=home)
            collector.collect_all(startup=True)
            stop = threading.Event()
            writer = self._writer(stop, lambda: _atomic_write(real, {"model": "claude-opus-5"}))
            writer.start()
            watch_loop(collector, debounce=0.05, stop=stop)
            writer.join(timeout=5)
            (event,) = store.query_events()
            assert (event.key, event.new) == ("model", "claude-opus-5")

    def test_a_burst_of_writes_is_debounced_into_one_pass(self, collector, home):
        collector.collect_all(startup=True)
        stop = threading.Event()

        def burst():
            for n in range(6):
                write_flags(home, {"tengu_a": True, "tengu_b": n}, FETCH_B + n)

        writer = self._writer(stop, burst, after=1.5)
        writer.start()
        watch_loop(collector, debounce=0.4, stop=stop)
        writer.join(timeout=5)
        # One pass over the final contents: two keys changed, not six passes' worth.
        events = collector.store.query_events()
        assert sorted(event.key for event in events) == ["flags.tengu_a", "flags.tengu_b"]
        assert len({event.ts for event in events}) == 1

    def test_the_loop_stops_promptly_when_asked(self, collector):
        stop = threading.Event()
        threading.Timer(0.2, stop.set).start()
        started = time.monotonic()
        watch_loop(collector, debounce=0.05, stop=stop)
        assert time.monotonic() - started < 3

    def test_unrelated_writes_in_the_watched_directory_trigger_nothing(self, collector, home):
        """The flag cache lives in $HOME, which is full of files we do not track."""
        collector.collect_all(startup=True)
        stop = threading.Event()

        def churn():
            for n in range(10):
                (home / f"noise-{n}.txt").write_text("x")
                time.sleep(0.02)

        before = collector.passes
        writer = self._writer(stop, churn, after=0.6)
        writer.start()
        watch_loop(collector, debounce=0.2, stop=stop)
        writer.join(timeout=5)
        # An unchanged file writes no events however many passes run, so count the passes:
        # exactly one, the loop's startup pass, and none caused by the churn.
        assert collector.passes == before + 1
        assert collector.store.query_events() == []

    def test_a_tracked_change_is_collected_despite_continuous_unrelated_churn(
        self, collector, home
    ):
        """Unrelated events must not defer a tracked change indefinitely, hence max_wait.

        The churn deliberately outlasts the stop: if it ended first, the loop's final read would
        see the quiet period and collect anyway, and the test would hold with or without the cap.
        Distinct filenames because the kernel coalesces identical consecutive inotify events.
        """
        collector.collect_all(startup=True)
        stop = threading.Event()

        def work():
            time.sleep(0.3)  # let the watches register
            write_flags(home, {"tengu_a": True}, FETCH_B)
            for n in range(80):  # ~2.0s, past the stop below
                (home / f"noise-{n}.txt").write_text("x")
                time.sleep(0.025)

        writer = threading.Thread(target=work)
        writer.start()
        # Stop well before the churn ends, but after max_wait should have forced a pass.
        threading.Timer(1.4, stop.set).start()
        watch_loop(collector, debounce=0.5, stop=stop, max_wait=0.5)
        writer.join(timeout=10)
        assert [event.key for event in collector.store.query_events()] == ["flags.tengu_a"]

    def test_the_loop_runs_a_startup_pass_before_waiting(self, collector, home):
        """A change made while the service was down must be recorded as the gap it is, not
        waited on until some later unrelated write happens to arrive."""
        collector.collect_all(startup=True)
        write_settings(home, {"model": "claude-opus-5"})  # while the collector was not running
        stop = threading.Event()
        threading.Timer(0.6, stop.set).start()
        watch_loop(collector, debounce=0.05, stop=stop)
        (event,) = collector.store.query_events()
        assert (event.key, event.new) == ("model", "claude-opus-5")
        assert event.attribution == "startup_gap"

    def test_a_directory_that_appears_later_is_watched(self, tmp_path):
        home = tmp_path / "home"
        (home / ".claude").mkdir(parents=True)
        write_flags(home, {"tengu_a": False}, FETCH_A)
        target = tmp_path / "config-repo" / "settings.json"
        (home / ".claude" / "settings.json").symlink_to(target)  # dangling for now
        with Store(tmp_path / "cgw.db") as store:
            collector = Collector(store=store, sources=resolve_sources(home=home), home=home)
            collector.collect_all(startup=True)
            stop = threading.Event()

            def late():
                time.sleep(0.3)
                target.parent.mkdir(parents=True)
                _atomic_write(target, {"model": "claude-opus-5"})
                time.sleep(6.5)  # past the rewatch interval
                stop.set()

            writer = threading.Thread(target=late)
            writer.start()
            watch_loop(collector, debounce=0.05, stop=stop)
            writer.join(timeout=10)
            assert store.load_state(SETTINGS) == {"model": "claude-opus-5"}

    def test_an_unreadable_source_is_retried_within_the_same_burst(
        self, collector, home, monkeypatch
    ):
        """A read can land mid-rename. The burst's inotify events are consumed by the failed
        pass, so without a re-arm the change waits for the next unrelated write — which for
        settings, written a few times a month, can mean staying stale indefinitely.

        The failure is injected rather than raced, because a second real write would re-arm the
        debounce by itself and prove nothing about the retry.
        """
        collector.collect_all(startup=True)
        real_read_json = watch_module.read_json
        armed: list[bool] = []
        failed: list[Path] = []

        def read_json_failing_once(path, **kwargs):
            # Armed only once the new contents are about to land, so the failure hits the pass
            # for *this* burst. Armed from the start it would hit the loop's startup pass, which
            # the ordinary debounce then papers over, and the test would prove nothing.
            if path.name == "settings.json" and armed and not failed:
                failed.append(path)
                raise SourceUnavailable("simulated partial read during rename")
            return real_read_json(path, **kwargs)

        monkeypatch.setattr(watch_module, "read_json", read_json_failing_once)

        def arm_then_write():
            armed.append(True)
            write_settings(home, {"model": "claude-opus-5"})

        stop = threading.Event()
        writer = self._writer(stop, arm_then_write, after=1.2)
        writer.start()
        watch_loop(collector, debounce=0.1, stop=stop)
        writer.join(timeout=5)
        assert failed, "the simulated failure never happened, so nothing was proven"
        (event,) = collector.store.query_events()
        assert (event.key, event.new) == ("model", "claude-opus-5")

    def test_a_crash_in_one_pass_does_not_kill_the_loop(self, collector, home, monkeypatch):
        collector.collect_all(startup=True)
        calls = []

        def explode(*_args, **_kwargs):
            calls.append(1)
            raise RuntimeError("boom")

        monkeypatch.setattr(collector, "collect_all", explode)
        stop = threading.Event()
        writer = self._writer(stop, lambda: write_flags(home, {"tengu_a": True}, FETCH_B))
        writer.start()
        watch_loop(collector, debounce=0.05, stop=stop)
        writer.join(timeout=5)
        assert calls  # it was called, it raised, and the loop still returned normally
