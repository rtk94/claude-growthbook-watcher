"""`collector_runs`: a row per `cgw watch` start, a heartbeat, and the migration-seeded run."""

import sqlite3
import threading
import time
from datetime import UTC, datetime

import pytest
from test_store_v2 import V1_DDL
from test_watch import FETCH_A, FETCH_B, write_flags, write_settings

from claude_growthbook_watcher.sources import resolve_sources
from claude_growthbook_watcher.store import Store
from claude_growthbook_watcher.watch import Collector, _Heartbeat, watch_loop

# ADR reading: `watch_loop(collector, ..., heartbeat_interval=60.0)` inserts a `collector_runs`
# row before the startup pass (alive_at == started_at), sets `startup_flag_events` to the number
# of *flag* events the startup pass wrote (settings events do not count), and then updates
# `alive_at` every `heartbeat_interval` seconds from the loop's own thread.
# ADR reading: if the startup pass raises, `startup_flag_events` stays NULL (unknown, not 0).
# ADR reading: the store API is `Store.start_run()`/`Store.heartbeat(run_id)`; tests only
# monkeypatch `Store.heartbeat` to make it fail.


SEED_AT = "2026-12-10T06:17:15.123456+00:00"


def runs(db):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM collector_runs ORDER BY id")]
    finally:
        conn.close()


def parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


@pytest.fixture
def home(tmp_path):
    (tmp_path / ".claude").mkdir()
    write_flags(tmp_path, {"tengu_a": False}, FETCH_A)
    write_settings(tmp_path, {"model": "claude-opus-4-8"})
    return tmp_path


@pytest.fixture
def db(tmp_path):
    return tmp_path / "cgw.db"


@pytest.fixture
def collector(home, db):
    store = Store(db)
    yield Collector(store=store, sources=resolve_sources(home=home), home=home)
    store.close()


def run_loop(collector, seconds, **kw):
    stop = threading.Event()
    threading.Timer(seconds, stop.set).start()
    watch_loop(collector, debounce=0.05, stop=stop, **kw)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeStore:
    """Just enough of Store for the run row and heartbeat; no database, no threads."""

    def __init__(self, *, fail_start=0):
        self.fail_start = fail_start
        self.start_calls = 0
        self.beats = []
        self.counts = []
        self.events = 0

    def start_run(self):
        self.start_calls += 1
        if self.start_calls <= self.fail_start:
            raise sqlite3.OperationalError("database is locked")
        return 7

    def heartbeat(self, run_id):
        self.beats.append(run_id)

    def latest_event_id(self):
        return self.events

    def set_startup_flag_events(self, run_id, count):
        self.counts.append((run_id, count))

    def count_flag_events_after(self, event_id):
        return 0


class FakeCollector:
    def __init__(self, store):
        self.store = store
        self.last_skipped = frozenset()

    def collect_all(self, startup=False):
        return 0

    def should_retry(self):
        return False


class TestRunRow:
    """Direct tests of the loop's `_Heartbeat`: no wall-clock timers."""

    def beat(self, collector, **kw):
        return _Heartbeat(collector, 60, **kw)

    def test_a_fresh_start_writes_one_run_row(self, collector, db):
        before = datetime.now(UTC)
        self.beat(collector)
        (row,) = runs(db)
        assert before <= parse(row["started_at"]) <= datetime.now(UTC)
        assert row["reconstructed"] == 0
        assert row["alive_at"] == row["started_at"]

    def test_timestamps_use_the_one_stored_format(self, collector, db):
        self.beat(collector)
        (row,) = runs(db)
        for value in (row["started_at"], row["alive_at"]):
            assert value.endswith("+00:00") and len(value) == len(
                "2026-12-10T10:00:00.123456+00:00"
            )

    def test_the_first_ever_pass_counts_no_flag_events(self, collector, db):
        self.beat(collector).startup_pass()
        assert runs(db)[0]["startup_flag_events"] == 0

    def test_flag_changes_found_at_startup_are_counted(self, collector, home, db):
        collector.collect_all(startup=True)
        write_flags(home, {"tengu_a": True, "tengu_b": 1}, FETCH_B)  # while the service was down
        self.beat(collector).startup_pass()
        assert runs(db)[0]["startup_flag_events"] == 2

    def test_settings_changes_at_startup_do_not_count_as_flag_events(self, collector, home, db):
        collector.collect_all(startup=True)
        write_settings(home, {"model": "claude-opus-5"})
        self.beat(collector).startup_pass()
        assert runs(db)[0]["startup_flag_events"] == 0
        assert [e.key for e in collector.store.query_events()] == ["model"]

    def test_a_crashed_startup_pass_leaves_the_count_unknown(self, collector, monkeypatch, db):
        def explode(*_a, **_k):
            raise RuntimeError("boom")

        monkeypatch.setattr(collector, "collect_all", explode)
        self.beat(collector).startup_pass()
        (row,) = runs(db)
        assert row["startup_flag_events"] is None

    def test_a_restart_adds_a_second_row_and_freezes_the_first(self, collector, db):
        first_beat = self.beat(collector)
        first_beat.startup_pass()
        first = runs(db)[0]
        time.sleep(0.01)
        self.beat(collector).startup_pass()
        one, two = runs(db)
        assert one == first
        assert two["id"] > one["id"] and two["started_at"] > one["alive_at"]
        assert two["reconstructed"] == 0

    def test_a_restart_from_another_process_is_a_second_row_too(self, home, db):
        for _ in range(2):
            with Store(db) as store:
                _Heartbeat(
                    Collector(store=store, sources=resolve_sources(home=home), home=home), 60
                )
        assert len(runs(db)) == 2


class TestStartupCountWhenFlagsWereSkipped:
    def test_a_skipped_flags_source_leaves_the_count_unknown(self, collector, home, db):
        collector.collect_all(startup=True)  # baseline
        (home / ".claude.json").write_text("{ half written")
        beat = _Heartbeat(collector, 60)
        beat.startup_pass()
        assert runs(db)[0]["startup_flag_events"] is None

    def test_a_later_pass_that_reads_flags_sets_the_count(self, collector, home, db):
        collector.collect_all(startup=True)
        (home / ".claude.json").write_text("{ half written")
        beat = _Heartbeat(collector, 60)
        beat.startup_pass()
        write_flags(home, {"tengu_a": True}, FETCH_B)
        collector.collect_all()
        beat.after_pass(ok=True)
        assert runs(db)[0]["startup_flag_events"] == 1

    def test_a_later_pass_that_skips_again_leaves_it_unknown(self, collector, home, db):
        collector.collect_all(startup=True)
        (home / ".claude.json").write_text("{ half written")
        beat = _Heartbeat(collector, 60)
        beat.startup_pass()
        collector.collect_all()
        beat.after_pass(ok=True)
        assert runs(db)[0]["startup_flag_events"] is None

    def test_the_count_is_set_once(self, collector, home, db):
        collector.collect_all(startup=True)
        (home / ".claude.json").write_text("{ half written")
        beat = _Heartbeat(collector, 60)
        beat.startup_pass()
        write_flags(home, {"tengu_a": True}, FETCH_B)
        collector.collect_all()
        beat.after_pass(ok=True)
        write_flags(home, {"tengu_a": False}, FETCH_B + 1)
        collector.collect_all()
        beat.after_pass(ok=True)
        assert runs(db)[0]["startup_flag_events"] == 1


class TestHeartbeat:
    def test_alive_at_is_written_only_when_the_interval_has_passed(self):
        clock, store = FakeClock(), FakeStore()
        beat = _Heartbeat(FakeCollector(store), 60, clock=clock)
        clock.now += 59
        beat.maybe()
        assert store.beats == []
        clock.now += 1
        beat.maybe()
        assert store.beats == [7]
        beat.maybe()
        assert store.beats == [7]  # the interval restarts from the beat
        clock.now += 60
        beat.maybe()
        assert store.beats == [7, 7]

    def test_a_failing_heartbeat_raises_nothing_and_is_tried_again_next_interval(self):
        clock, store = FakeClock(), FakeStore()

        def explode(_run_id):
            raise sqlite3.OperationalError("database is locked")

        store.heartbeat = explode
        beat = _Heartbeat(FakeCollector(store), 60, clock=clock)
        clock.now += 60
        beat.maybe()  # must not raise

    def test_a_failed_start_run_does_not_raise(self):
        store = FakeStore(fail_start=1)
        beat = _Heartbeat(FakeCollector(store), 60, clock=FakeClock())
        assert beat.run_id is None
        beat.startup_pass()  # no run row: nothing to record, and no crash

    def test_a_failed_start_run_is_retried_from_the_heartbeat_tick(self):
        clock, store = FakeClock(), FakeStore(fail_start=2)
        beat = _Heartbeat(FakeCollector(store), 60, clock=clock)
        clock.now += 60
        beat.maybe()
        assert beat.run_id is None and store.start_calls == 2 and store.beats == []
        clock.now += 60
        beat.maybe()
        assert beat.run_id == 7 and store.start_calls == 3
        clock.now += 60
        beat.maybe()
        assert store.beats == [7]

    def test_no_retry_before_the_interval(self):
        clock, store = FakeClock(), FakeStore(fail_start=1)
        beat = _Heartbeat(FakeCollector(store), 60, clock=clock)
        clock.now += 30
        beat.maybe()
        assert store.start_calls == 1

    def test_a_late_run_row_does_not_claim_a_startup_count(self):
        clock, store = FakeClock(), FakeStore(fail_start=1)
        beat = _Heartbeat(FakeCollector(store), 60, clock=clock)
        beat.startup_pass()
        clock.now += 60
        beat.maybe()
        beat.after_pass(ok=True)
        assert store.counts == []


class TestTheLoopEndToEnd:
    def test_startup_retry_run_row_and_heartbeats_on_the_loop_thread(
        self, collector, monkeypatch, db
    ):
        from claude_growthbook_watcher import watch as watch_module
        from claude_growthbook_watcher.sources import SourceUnavailable

        real = watch_module.read_json
        failed = []

        def flaky(path):
            if path.name == ".claude.json" and not failed:  # the flags file, once, at startup
                failed.append(path)
                raise SourceUnavailable("mid-rename")
            return real(path)

        monkeypatch.setattr(watch_module, "read_json", flaky)
        threads = set()
        original = collector.store.heartbeat

        def spy(*args, **kwargs):
            threads.add(threading.current_thread())
            return original(*args, **kwargs)

        monkeypatch.setattr(collector.store, "heartbeat", spy)
        run_loop(collector, 0.7, heartbeat_interval=0.1)
        (row,) = runs(db)
        assert row["startup_flag_events"] == 0  # the retry read flags; not left unknown
        assert row["alive_at"] > row["started_at"]
        assert threads == {threading.current_thread()}

    def test_failing_run_row_and_heartbeat_do_not_stop_collection(
        self, collector, home, monkeypatch, db
    ):
        collector.collect_all(startup=True)
        real_start = collector.store.start_run
        attempts = []

        def flaky_start():
            attempts.append(1)
            if len(attempts) == 1:
                raise sqlite3.OperationalError("database is locked")
            return real_start()

        def explode(*_a, **_k):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(collector.store, "start_run", flaky_start)
        monkeypatch.setattr(collector.store, "heartbeat", explode)
        stop = threading.Event()

        def writer():
            time.sleep(0.3)
            write_flags(home, {"tengu_a": True}, FETCH_B)
            time.sleep(0.7)
            stop.set()

        thread = threading.Thread(target=writer)
        thread.start()
        watch_loop(collector, debounce=0.05, stop=stop, heartbeat_interval=0.1)
        thread.join(timeout=5)
        assert [e.key for e in collector.store.query_events()] == ["flags.tengu_a"]
        assert len(runs(db)) == 1  # the retry from the tick created it


class TestSeededRun:
    def build_v1(self, db, *, flags_at=SEED_AT, extra=()):
        conn = sqlite3.connect(db)
        for ddl in V1_DDL:
            conn.execute(ddl)
        conn.execute("INSERT INTO meta VALUES ('schema_version', '1')")
        if flags_at:
            conn.execute("INSERT INTO state VALUES ('flags', 'flags.a', 'true', ?)", (flags_at,))
            conn.execute(
                "INSERT INTO state VALUES ('flags', 'flags.b','false','2026-12-10T08:00:00+00:00')"
            )
        for sql in extra:
            conn.execute(sql)
        conn.commit()
        conn.close()

    def test_a_v1_database_gets_one_reconstructed_run(self, db):
        self.build_v1(db)
        with Store(db):
            pass
        (row,) = runs(db)
        assert row["reconstructed"] == 1
        assert row["started_at"] == SEED_AT
        # The newest evidence the old collector was alive (flags.b's state stamp), not the
        # migration time: nothing shows it ran after that.
        assert row["alive_at"] == "2026-12-10T08:00:00.000000+00:00"
        assert row["startup_flag_events"] is None

    @pytest.mark.parametrize(
        ("extra", "expected"),
        [
            (
                (
                    "INSERT INTO events (ts, source, key, attribution) VALUES"
                    " ('2026-12-10T09:00:00.500000+00:00', 'flags', 'flags.a', 'server')",
                ),
                "2026-12-10T09:00:00.500000+00:00",
            ),
            (
                ("INSERT INTO meta VALUES ('seen.settings', '2026-12-10T09:30:00.250000+00:00')",),
                "2026-12-10T09:30:00.250000+00:00",
            ),
            (
                # 2026-12-10T10:15:00Z in epoch milliseconds
                ("INSERT INTO meta VALUES ('fetched_ms.flags', '1796897700000')",),
                None,  # computed below
            ),
            (
                (
                    "INSERT INTO state VALUES"
                    " ('settings', 'model', '1', '2026-12-10T11:00:00+00:00')",
                ),
                "2026-12-10T11:00:00.000000+00:00",
            ),
        ],
    )
    def test_alive_at_is_the_newest_evidence_of_any_kind(self, db, extra, expected):
        self.build_v1(db, extra=extra)
        if expected is None:
            expected = datetime.fromtimestamp(1796897700, tz=UTC).isoformat(timespec="microseconds")
        with Store(db):
            pass
        assert runs(db)[0]["alive_at"] == expected

    def test_the_run_starts_at_the_earliest_flag_state_not_a_settings_one(self, db):
        self.build_v1(
            db,
            extra=(
                "INSERT INTO state VALUES ('settings','model','1','2026-12-09T01:00:00+00:00')",
            ),
        )
        with Store(db):
            pass
        assert runs(db)[0]["started_at"] == "2026-12-10T06:17:15.123456+00:00"

    def test_a_second_precision_stamp_is_normalised_to_the_stored_format(self, db):
        # AGENTS.md says state.updated_at is isoformat(); a whole-second value drops the fraction.
        self.build_v1(db, flags_at="2026-12-10T06:17:15+00:00")
        with Store(db):
            pass
        assert runs(db)[0]["started_at"] == "2026-12-10T06:17:15.000000+00:00"

    def test_reopening_does_not_seed_again(self, db):
        self.build_v1(db)
        for _ in range(3):
            with Store(db):
                pass
        assert len(runs(db)) == 1

    def test_a_database_with_no_flag_state_gets_no_seed(self, db):
        self.build_v1(db, flags_at=None)
        with Store(db):
            pass
        assert runs(db) == []

    def test_a_fresh_database_gets_no_seed(self, db):
        with Store(db):
            pass
        assert runs(db) == []

    def test_a_real_run_after_the_seed_is_a_second_row(self, db, home):
        self.build_v1(db)
        with Store(db) as store:
            run_loop(
                Collector(store=store, sources=resolve_sources(home=home), home=home),
                0.4,
                heartbeat_interval=60,
            )
        seeded, real = runs(db)
        assert (seeded["reconstructed"], real["reconstructed"]) == (1, 0)
