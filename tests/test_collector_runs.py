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
from claude_growthbook_watcher.watch import Collector, watch_loop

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


class TestRunRow:
    def test_a_fresh_start_writes_one_run_row(self, collector, db):
        before = datetime.now(UTC)
        run_loop(collector, 0.5, heartbeat_interval=60)
        (row,) = runs(db)
        assert before <= parse(row["started_at"]) <= datetime.now(UTC)
        assert row["reconstructed"] == 0
        assert row["alive_at"] >= row["started_at"]

    def test_timestamps_use_the_one_stored_format(self, collector, db):
        run_loop(collector, 0.4, heartbeat_interval=60)
        (row,) = runs(db)
        for value in (row["started_at"], row["alive_at"]):
            assert value.endswith("+00:00") and len(value) == len(
                "2026-12-10T10:00:00.123456+00:00"
            )

    def test_the_first_ever_pass_counts_no_flag_events(self, collector, db):
        run_loop(collector, 0.4, heartbeat_interval=60)
        assert runs(db)[0]["startup_flag_events"] == 0

    def test_flag_changes_found_at_startup_are_counted(self, collector, home, db):
        collector.collect_all(startup=True)
        write_flags(home, {"tengu_a": True, "tengu_b": 1}, FETCH_B)  # while the service was down
        run_loop(collector, 0.5, heartbeat_interval=60)
        assert runs(db)[0]["startup_flag_events"] == 2

    def test_settings_changes_at_startup_do_not_count_as_flag_events(self, collector, home, db):
        collector.collect_all(startup=True)
        write_settings(home, {"model": "claude-opus-5"})
        run_loop(collector, 0.5, heartbeat_interval=60)
        assert runs(db)[0]["startup_flag_events"] == 0
        assert [e.key for e in collector.store.query_events()] == ["model"]

    def test_a_crashed_startup_pass_leaves_the_count_unknown(self, collector, monkeypatch, db):
        def explode(*_a, **_k):
            raise RuntimeError("boom")

        monkeypatch.setattr(collector, "collect_all", explode)
        run_loop(collector, 0.4, heartbeat_interval=60)
        (row,) = runs(db)
        assert row["startup_flag_events"] is None

    def test_a_restart_adds_a_second_row_and_freezes_the_first(self, collector, db):
        run_loop(collector, 0.5, heartbeat_interval=0.1)
        first = runs(db)[0]
        time.sleep(0.3)
        run_loop(collector, 0.5, heartbeat_interval=0.1)
        one, two = runs(db)
        assert one == first
        assert two["id"] > one["id"] and two["started_at"] > one["alive_at"]
        assert two["reconstructed"] == 0

    def test_a_restart_from_another_process_is_a_second_row_too(self, home, db):
        for _ in range(2):
            with Store(db) as store:
                run_loop(
                    Collector(store=store, sources=resolve_sources(home=home), home=home),
                    0.4,
                    heartbeat_interval=60,
                )
        assert len(runs(db)) == 2


class TestHeartbeat:
    def test_alive_at_advances_while_the_loop_runs(self, collector, db):
        run_loop(collector, 1.2, heartbeat_interval=0.2)
        (row,) = runs(db)
        assert (parse(row["alive_at"]) - parse(row["started_at"])).total_seconds() >= 0.6

    def test_alive_at_is_visible_while_the_loop_is_still_running(self, collector, db):
        seen = []
        stop = threading.Event()

        def watcher():
            time.sleep(0.5)
            seen.append(runs(db)[0]["alive_at"])
            time.sleep(0.6)
            seen.append(runs(db)[0]["alive_at"])
            stop.set()

        thread = threading.Thread(target=watcher)
        thread.start()
        watch_loop(collector, debounce=0.05, stop=stop, heartbeat_interval=0.1)
        thread.join(timeout=5)
        assert seen[1] > seen[0]

    def test_the_default_interval_does_not_heartbeat_within_a_second(self, collector, db):
        run_loop(collector, 0.8)
        (row,) = runs(db)
        assert row["alive_at"] == row["started_at"]

    def test_only_the_loops_own_run_is_updated(self, collector, db):
        run_loop(collector, 0.3, heartbeat_interval=60)
        first = runs(db)[0]
        run_loop(collector, 0.8, heartbeat_interval=0.1)
        assert runs(db)[0] == first

    def test_a_failing_heartbeat_does_not_kill_the_loop_or_stop_collection(
        self, collector, home, monkeypatch, db
    ):
        collector.collect_all(startup=True)

        def explode(*_a, **_k):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(collector.store, "heartbeat", explode)
        stop = threading.Event()

        def writer():
            time.sleep(0.3)
            write_flags(home, {"tengu_a": True}, FETCH_B)
            time.sleep(0.8)
            stop.set()

        thread = threading.Thread(target=writer)
        thread.start()
        watch_loop(collector, debounce=0.05, stop=stop, heartbeat_interval=0.05)
        thread.join(timeout=5)
        assert [e.key for e in collector.store.query_events()] == ["flags.tengu_a"]

    def test_heartbeats_do_not_split_a_debounced_burst(self, collector, home):
        collector.collect_all(startup=True)
        stop = threading.Event()

        def burst():
            time.sleep(0.3)
            for n in range(6):
                write_flags(home, {"tengu_a": True, "tengu_b": n}, FETCH_B + n)
                time.sleep(0.05)
            time.sleep(1.2)
            stop.set()

        thread = threading.Thread(target=burst)
        thread.start()
        watch_loop(collector, debounce=0.4, stop=stop, heartbeat_interval=0.05)
        thread.join(timeout=5)
        events = collector.store.query_events()
        assert sorted(e.key for e in events) == ["flags.tengu_a", "flags.tengu_b"]
        assert len({e.ts for e in events}) == 1

    def test_heartbeats_run_on_the_loop_thread_only(self, collector, monkeypatch):
        """A sqlite connection belongs to its creating thread: no timer thread may write."""
        threads = set()
        original = collector.store.heartbeat

        def spy(*args, **kwargs):
            threads.add(threading.current_thread())
            return original(*args, **kwargs)

        monkeypatch.setattr(collector.store, "heartbeat", spy)
        run_loop(collector, 0.8, heartbeat_interval=0.1)
        assert threads == {threading.current_thread()}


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
        before = datetime.now(UTC)
        with Store(db):
            pass
        (row,) = runs(db)
        assert row["reconstructed"] == 1
        assert row["started_at"] == SEED_AT
        assert before <= parse(row["alive_at"]) <= datetime.now(UTC)
        assert row["startup_flag_events"] is None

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
