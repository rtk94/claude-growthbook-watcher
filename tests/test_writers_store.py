"""ADR 0006 stage 2: schema v5, ``Store.writer_inputs`` / ``replace_writers`` / ``rebuild_writers``
and the rebuild step of ``cgw ingest``.

Interpretation choices (the tests pin them):

* ``WriterInputs`` is a dataclass with ``baseline_ts: str``, ``baseline: dict``,
  ``passes: list[FlagPass]``, ``sessions: list[SessionStart]``, ``activity: list[Activity]``.
  It is defined in ``store.py`` because ``writers.py`` must not import ``store``.
* ``WriterStats`` is a dataclass with ``passes`` (one per ``flag_writers`` row: the baseline, every
  pass, ``not_a_fetch`` included), ``cli`` and ``desktop`` (rows with status ``assigned`` of that
  kind), ``ambiguous_kind``, ``ambiguous_version`` (rows with that status) and ``flaps`` (rows of
  ``client_flag_changes`` with status ``flap``: a pair counts 2, as in the ADR's validation table).
* ``IngestStats.writers`` is that ``WriterStats``.
* No flags state at all: both tables are empty and the stats are all zero. A flags state with no
  events: exactly one row, the baseline (watermark 0).
* ``SessionStart.first_ts`` is the earliest ``requests``/``marks`` ts of the session, its version
  the ``cc_version`` of its earliest request; a session without a mapped kind or without a request
  version is left out. ``Activity`` is one entry per request with a ``cc_version`` and a mapped
  kind, at or after ``baseline - 24 h``.
* The rebuild classifies with the real ``SIGNATURE``, so the fixtures derive their states from it.
"""

import re
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from claude_growthbook_watcher import store as store_mod
from claude_growthbook_watcher.cli import main
from claude_growthbook_watcher.clients import Client
from claude_growthbook_watcher.diff import MISSING, diff_states
from claude_growthbook_watcher.flagstate import state_at
from claude_growthbook_watcher.ingest import run_ingest
from claude_growthbook_watcher.records import Facts
from claude_growthbook_watcher.store import _V1, _V2, _V3, _V4, SCHEMA_VERSION, Store
from claude_growthbook_watcher.times import utc_iso
from claude_growthbook_watcher.writers import (
    ABSENT,
    HEADLESS_SIGNATURE,
    PRESENT,
    SIGNATURE,
    Activity,
    ProfileChange,
    SessionStart,
    Writer,
)

T0 = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
V = "2.1.341"
BOTH = f"cli {V}, desktop {V}"


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def iso(minutes: float) -> str:
    return utc_iso(at(minutes))


def sig_state(kind: str, **extra) -> dict:
    """A cache state the real signature reads as ``kind``, plus a key that never changes."""
    state: dict = {"flags.stable": 1}
    for entry in SIGNATURE:
        want = getattr(entry, kind)
        if want is ABSENT:
            continue
        state[entry.key] = True if want is PRESENT else want
    state.update({f"flags.{k}": v for k, v in extra.items()})
    return state


class Log:
    """Writes flag events the way the collector does: one ``commit`` per pass."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self.state: dict = {}

    def baseline(self, state: dict, minute: float = 0) -> None:
        self.store.commit("flags", state, [], ts=iso(minute), attribution="startup_gap")
        self.state = dict(state)

    def pass_(self, state: dict, minute: float, clients: str | None = BOTH, **kw) -> None:
        detail = f"server push; clients: {clients}" if clients else None
        self.store.commit(
            "flags",
            state,
            diff_states(self.state, state),
            ts=iso(minute),
            attribution="server",
            detail=detail,
            **kw,
        )
        self.state = dict(state)


def seed_session(store, sid, entrypoint, requests=(), marks=()):
    """``requests``: ``(message_id, minute, cc_version)``; ``marks``: ``(uuid, minute)``."""
    session: dict = {"session_id": sid}
    if entrypoint is not None:
        session["entrypoint"] = entrypoint
    store.write_facts(
        Facts(
            requests=[
                {
                    "message_id": m,
                    "session_id": sid,
                    "ts": iso(minute),
                    "model": "model-x",
                    "cc_version": version,
                }
                for m, minute, version in requests
            ],
            marks=[
                {"uuid": u, "session_id": sid, "ts": iso(minute), "kind": "prompt"}
                for u, minute in marks
            ],
            sessions=[session],
        )
    )


def seed_interleaved(store: Store) -> Log:
    """Desktop (D) and CLI (C) write alternately; only C ever sees ``knob`` go 0 to 1."""
    seed_session(store, "desk", "claude-desktop", [("md", -10, V)])
    seed_session(store, "term", "cli", [("mc", -20, V)])
    log = Log(store)
    log.baseline(sig_state("desktop", knob=0), 0)
    for minute in (30, 90, 150, 210):  # C
        log.pass_(sig_state("cli", knob=1 if minute >= 150 else 0), minute)
        d = minute + 30
        if d <= 180:
            log.pass_(sig_state("desktop", knob=0), d)
    return log


def table(store: Store, name: str) -> list[tuple]:
    order = "ts" if name == "flag_writers" else "ts, key"
    return [tuple(r) for r in store.rows(f"SELECT * FROM {name} ORDER BY {order}")]


def events_snapshot(store: Store) -> list[tuple]:
    return [tuple(r) for r in store.rows("SELECT * FROM events ORDER BY id")]


@pytest.fixture
def db(tmp_path):
    return tmp_path / "cgw.db"


@pytest.fixture
def store(db):
    with Store(db) as s:
        yield s


# ------------------------------------------------------------------ schema v5


FLAG_WRITERS = (
    "ts", "watermark", "status", "kind", "version", "how", "votes", "prev_ts", "state_ts",
    "changes",
)  # fmt: skip
CLIENT_CHANGES = (
    "ts", "kind", "version", "prev_ts", "key", "old_json", "new_json", "status",
)  # fmt: skip


class TestSchemaV5:
    def test_the_schema_version_is_at_least_five(self):
        assert SCHEMA_VERSION >= 5

    def test_a_fresh_database_has_both_tables_with_the_adr_columns(self, store):
        assert store.schema_version() == SCHEMA_VERSION
        writers = store.rows("PRAGMA table_info(flag_writers)")
        assert tuple(r["name"] for r in writers) == FLAG_WRITERS
        assert [r["name"] for r in writers if r["pk"]] == ["ts"]
        assert {r["name"] for r in writers if r["notnull"]} == {"ts", "watermark", "status"}
        changes = store.rows("PRAGMA table_info(client_flag_changes)")
        assert tuple(r["name"] for r in changes) == CLIENT_CHANGES
        assert sorted(r["name"] for r in changes if r["pk"]) == ["key", "ts"]
        index = store.rows("PRAGMA index_info(flag_writers_profile)")
        assert [r["name"] for r in index] == ["kind", "version", "ts"]

    def test_a_v4_database_upgrades_and_keeps_its_transcript_offsets(self, db):
        conn = sqlite3.connect(db)
        for statement in (*_V1, *_V2, *_V3, *_V4):
            conn.execute(statement)
        conn.execute("INSERT INTO meta VALUES ('schema_version', '4')")
        conn.executemany(
            "INSERT INTO transcript_files (path, dev, inode, size, mtime_ns, offset)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            [("/x/a.jsonl", 1, 2, 300, 12345, 300), ("/x/b.jsonl", 1, 3, 90, 777, 64)],
        )
        conn.execute(
            "INSERT INTO events (ts, source, key, new_json, attribution)"
            " VALUES ('2026-12-10T10:00:00.000000+00:00', 'flags', 'flags.a', 'true', 'server')"
        )
        conn.commit()
        before = conn.execute("SELECT * FROM transcript_files ORDER BY path").fetchall()
        conn.close()
        assert all(row[5] > 0 for row in before)

        with Store(db) as upgraded:
            assert upgraded.schema_version() == SCHEMA_VERSION
            assert upgraded.rows("SELECT COUNT(*) AS n FROM flag_writers")[0]["n"] == 0
            assert upgraded.rows("SELECT COUNT(*) AS n FROM client_flag_changes")[0]["n"] == 0
        conn = sqlite3.connect(db)
        try:
            assert conn.execute("SELECT * FROM transcript_files ORDER BY path").fetchall() == before
            assert conn.execute("SELECT COUNT(*) FROM events").fetchone() == (1,)
        finally:
            conn.close()

    def test_an_older_build_refuses_a_v5_database(self, db, monkeypatch):
        with Store(db):
            pass
        conn = sqlite3.connect(db)
        found = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        assert found == (str(SCHEMA_VERSION),)
        conn.close()
        monkeypatch.setattr(store_mod, "SCHEMA_VERSION", 4)  # what a v4 build believes
        with pytest.raises(RuntimeError, match="newer"):
            Store(db)

    def test_reopening_a_v5_database_keeps_its_rows(self, db):
        with Store(db) as first:
            seed_interleaved(first)
            first.rebuild_writers()
            before = table(first, "flag_writers")
        with Store(db) as second:
            assert table(second, "flag_writers") == before


# ------------------------------------------------------------------ writer_inputs


class TestWriterInputs:
    def test_the_baseline_is_the_state_before_the_first_event_at_watermark_zero(self, store):
        log = Log(store)
        log.baseline({"flags.a": 1, "flags.b": 2, "flags.stable": 0}, 0)
        log.pass_({"flags.a": 2, "flags.b": 2, "flags.stable": 0}, 60)
        log.pass_({"flags.a": 2, "flags.stable": 0, "flags.c": 9}, 120)
        inputs = store.writer_inputs()
        assert inputs.baseline_ts == iso(0)
        assert inputs.baseline == {"flags.a": 1, "flags.b": 2, "flags.stable": 0}
        assert inputs.baseline == state_at(
            store.load_state("flags"), store.query_events(source="flags")
        )

    def test_one_flag_pass_per_ts_in_order_with_the_largest_event_id_as_watermark(self, store):
        log = Log(store)
        log.baseline({"flags.a": 1, "flags.b": 2, "flags.stable": 0}, 0)
        log.pass_({"flags.a": 2, "flags.b": 3, "flags.stable": 0}, 60)
        log.pass_({"flags.a": 2, "flags.stable": 0}, 120)
        ids = {
            r["ts"]: [e["id"] for e in store.rows("SELECT id FROM events WHERE ts = ?", (r["ts"],))]
            for r in store.rows("SELECT DISTINCT ts FROM events")
        }
        inputs = store.writer_inputs()
        assert [p.ts for p in inputs.passes] == [iso(60), iso(120)]
        assert [p.watermark for p in inputs.passes] == [max(ids[iso(60)]), max(ids[iso(120)])]
        assert max(ids[iso(60)]) < max(ids[iso(120)])
        got = [sorted((c.key, c.old, c.new) for c in p.changes) for p in inputs.passes]
        assert got == [
            [("flags.a", 1, 2), ("flags.b", 2, 3)],
            [("flags.b", 3, MISSING)],
        ]

    def test_two_commits_with_one_ts_are_one_pass(self, store):
        log = Log(store)
        base = {"flags.a": 1, "flags.b": 1, "flags.stable": 0}
        mid = {"flags.a": 2, "flags.b": 1, "flags.stable": 0}
        end = {"flags.a": 2, "flags.b": 2, "flags.stable": 0}
        log.baseline(base, 0)
        store.commit("flags", mid, diff_states(base, mid), ts=iso(60), attribution="server")
        store.commit("flags", end, diff_states(mid, end), ts=iso(60), attribution="server")
        (only,) = store.writer_inputs().passes
        assert only.ts == iso(60)
        assert sorted(c.key for c in only.changes) == ["flags.a", "flags.b"]
        assert only.watermark == store.latest_event_id()

    def test_clients_come_from_the_detail_of_the_pass(self, store):
        log = Log(store)
        log.baseline({"flags.a": 0, "flags.stable": 0}, 0)
        log.pass_({"flags.a": 1, "flags.stable": 0}, 10, clients=f"cli ?, desktop {V} x2")
        log.pass_({"flags.a": 2, "flags.stable": 0}, 20, clients=None)
        log.pass_({"flags.a": 3, "flags.stable": 0}, 30, clients=BOTH)
        first, second, third = store.writer_inputs().passes
        assert set(first.clients) == {Client("cli", None), Client("desktop", V)}
        assert second.clients is None
        assert set(third.clients) == {Client("cli", V), Client("desktop", V)}

    def test_settings_and_prompt_events_are_not_flag_passes(self, store):
        log = Log(store)
        log.baseline({"flags.a": 0, "flags.stable": 0}, 0)
        log.pass_({"flags.a": 1, "flags.stable": 0}, 10)
        flags_id = store.latest_event_id()
        store.commit(
            "settings",
            {"model": "opus"},
            diff_states({}, {"model": "opus"}),
            ts=iso(15),
            attribution="unknown",
        )
        store.commit(
            "prompts",
            {"prompts.n": 3},
            diff_states({}, {"prompts.n": 3}),
            ts=iso(16),
            attribution="unknown",
        )
        log.pass_({"flags.a": 2, "flags.stable": 0}, 20)
        inputs = store.writer_inputs()
        assert [p.ts for p in inputs.passes] == [iso(10), iso(20)]
        assert inputs.passes[0].watermark == flags_id
        assert inputs.passes[1].watermark == store.latest_event_id()
        assert "model" not in inputs.baseline and "prompts.n" not in inputs.baseline
        assert inputs.baseline_ts == iso(0)

    def test_sessions_and_activity_map_entrypoints_and_drop_unmapped_ones(self, store):
        log = Log(store)
        log.baseline({"flags.a": 0, "flags.stable": 0}, 0)
        seed_session(store, "c1", "cli", [("c1a", -30, V), ("c1b", -20, V)])
        seed_session(store, "d1", "claude-desktop", [("d1a", -10, "2.1.335")])
        seed_session(store, "sdk", "sdk-cli", [("sdka", -5, V)])
        seed_session(store, "blank", "", [("blanka", -5, V)])
        seed_session(store, "none", None, [("nonea", -5, V)])
        inputs = store.writer_inputs()
        assert sorted(inputs.sessions, key=lambda s: s.first_ts) == [
            SessionStart("cli", at(-30), V),
            SessionStart("desktop", at(-10), "2.1.335"),
            SessionStart("headless", at(-5), V),
        ]
        assert sorted(inputs.activity, key=lambda a: a.ts) == [
            Activity("cli", at(-30), V),
            Activity("cli", at(-20), V),
            Activity("desktop", at(-10), "2.1.335"),
            Activity("headless", at(-5), V),
        ]

    def test_a_session_starts_at_its_first_record_and_takes_its_first_requests_version(self, store):
        log = Log(store)
        log.baseline({"flags.a": 0, "flags.stable": 0}, 0)
        seed_session(
            store,
            "c1",
            "cli",
            [("late", -10, "2.1.345"), ("early", -20, V)],
            marks=[("p1", -25)],
        )
        (start,) = store.writer_inputs().sessions
        assert start == SessionStart("cli", at(-25), V)

    def test_requests_without_a_version_and_sessions_without_requests_are_left_out(self, store):
        log = Log(store)
        log.baseline({"flags.a": 0, "flags.stable": 0}, 0)
        seed_session(store, "c1", "cli", [("m1", -20, None)])
        seed_session(store, "c2", "cli", [], marks=[("p2", -20)])
        inputs = store.writer_inputs()
        assert inputs.sessions == [] and inputs.activity == []

    def test_activity_older_than_a_day_before_the_baseline_is_not_loaded(self, store):
        log = Log(store)
        log.baseline({"flags.a": 0, "flags.stable": 0}, 0)
        seed_session(
            store, "c1", "cli", [("old", -25 * 60, V), ("recent", -23 * 60, V)]
        )  # hours before the baseline
        assert [a.ts for a in store.writer_inputs().activity] == [at(-23 * 60)]

    def test_no_flags_state_gives_no_passes(self, store):
        inputs = store.writer_inputs()
        assert inputs.passes == [] and inputs.baseline == {}


# ------------------------------------------------------------------ rebuild


class TestRebuild:
    def test_interleaved_clients_give_no_change_from_the_alternation(self, store):
        seed_interleaved(store)
        assert len(events_snapshot(store)) >= 7 * 10  # the cache alternates, loudly
        stats = store.rebuild_writers()
        rows = store.rows("SELECT * FROM flag_writers ORDER BY ts")
        assert [r["kind"] for r in rows] == ["desktop", "cli"] * 4
        assert {r["status"] for r in rows} == {"assigned"}
        assert {r["version"] for r in rows} == {V}
        cli = [r for r in rows if r["kind"] == "cli"]
        assert [r["prev_ts"] for r in cli] == [None, iso(30), iso(90), iso(150)]
        assert [r["changes"] for r in rows] == [None, None, 0, 0, 0, 1, 0, 0]
        assert [r["state_ts"] for r in cli] == [iso(30), iso(30), iso(150), iso(150)]
        changes = [tuple(r) for r in store.rows("SELECT * FROM client_flag_changes")]
        assert changes == [(iso(150), "cli", V, iso(90), "flags.knob", "0", "1", "server")]
        assert (stats.passes, stats.cli, stats.desktop, stats.flaps) == (8, 4, 4, 0)

    def test_every_pass_row_carries_the_watermark_of_its_events(self, store):
        seed_interleaved(store)
        store.rebuild_writers()
        expected = {
            r["ts"]: r["wm"] for r in store.rows("SELECT ts, MAX(id) AS wm FROM events GROUP BY ts")
        }
        rows = store.rows("SELECT ts, watermark FROM flag_writers")
        assert {r["ts"]: r["watermark"] for r in rows if r["ts"] != iso(0)} == {
            ts: wm for ts, wm in expected.items() if ts != iso(0)
        }
        assert store.rows("SELECT watermark FROM flag_writers WHERE ts = ?", (iso(0),))[0][0] == 0

    def test_rebuilding_twice_gives_identical_rows(self, store):
        seed_interleaved(store)
        first_stats = store.rebuild_writers()
        first = (table(store, "flag_writers"), table(store, "client_flag_changes"))
        second_stats = store.rebuild_writers()
        assert (table(store, "flag_writers"), table(store, "client_flag_changes")) == first
        assert first[0] and first[1]
        assert first_stats == second_stats

    def test_a_rebuild_never_changes_events(self, store):
        log = seed_interleaved(store)
        log.pass_(sig_state("cli", knob=1, extra=5), 240, clients=None)
        store.commit(  # stored labels vary
            "settings", {"model": "opus"}, diff_states({}, {"model": "opus"}),
            ts=iso(245), attribution="prompt", detail="a /model entry",
        )  # fmt: skip
        before = events_snapshot(store)
        assert len({row[8] for row in before}) > 1  # more than one attribution
        store.rebuild_writers()
        store.rebuild_writers()
        assert events_snapshot(store) == before

    def test_a_rebuild_after_new_flag_events_includes_them(self, store):
        log = seed_interleaved(store)
        store.rebuild_writers()
        assert len(table(store, "flag_writers")) == 8
        log.pass_(sig_state("desktop", knob=7), 240)
        stats = store.rebuild_writers()
        rows = store.rows("SELECT * FROM flag_writers ORDER BY ts")
        assert len(rows) == 9 and rows[-1]["ts"] == iso(240)
        assert rows[-1]["watermark"] == store.latest_event_id()
        assert rows[-1]["kind"] == "desktop" and rows[-1]["changes"] == 1
        assert stats.passes == 9 and stats.desktop == 5
        keys = [(r["ts"], r["key"]) for r in store.rows("SELECT * FROM client_flag_changes")]
        assert keys == [(iso(150), "flags.knob"), (iso(240), "flags.knob")]

    def test_the_tables_are_replaced_not_appended_to(self, store):
        seed_interleaved(store)
        store.rebuild_writers()
        conn = sqlite3.connect(store.path)
        conn.execute("INSERT INTO flag_writers (ts, watermark, status) VALUES ('stale', 1, 'x')")
        conn.execute(
            "INSERT INTO client_flag_changes VALUES"
            " ('stale', 'cli', '1', 'p', 'flags.z', NULL, '1', 'server')"
        )
        conn.commit()
        conn.close()
        store.rebuild_writers()
        assert "stale" not in {r[0] for r in table(store, "flag_writers")}
        assert "stale" not in {r[0] for r in table(store, "client_flag_changes")}
        assert len(table(store, "flag_writers")) == 8

    def test_no_flags_state_leaves_both_tables_empty(self, store):
        stats = store.rebuild_writers()
        assert table(store, "flag_writers") == [] and table(store, "client_flag_changes") == []
        assert (stats.passes, stats.cli, stats.desktop) == (0, 0, 0)
        assert (stats.ambiguous_kind, stats.ambiguous_version, stats.flaps) == (0, 0, 0)

    def test_a_flags_state_without_events_gives_only_the_baseline_row(self, store):
        seed_session(store, "desk", "claude-desktop", [("md", -10, V)])
        Log(store).baseline(sig_state("desktop"), 0)
        stats = store.rebuild_writers()
        (row,) = store.rows("SELECT * FROM flag_writers")
        assert (row["ts"], row["watermark"], row["status"]) == (iso(0), 0, "assigned")
        assert (row["kind"], row["version"], row["changes"]) == ("desktop", V, None)
        assert table(store, "client_flag_changes") == []
        assert (stats.passes, stats.desktop, stats.cli) == (1, 1, 0)

    def test_a_pass_that_only_touches_unpin_keys_is_not_a_fetch(self, store):
        seed_session(store, "term", "cli", [("mc", -10, V)])
        log = Log(store)
        log.baseline(sig_state("cli", **{"x": 0}), 0)
        log.pass_({**sig_state("cli", x=0), "unpin.opus": True}, 10)
        stats = store.rebuild_writers()
        row = store.rows("SELECT * FROM flag_writers WHERE ts = ?", (iso(10),))[0]
        assert row["status"] == "not_a_fetch"
        assert row["kind"] is None and row["version"] is None and row["changes"] is None
        assert row["watermark"] == store.latest_event_id()
        assert table(store, "client_flag_changes") == []
        assert stats.passes == 2 and stats.cli == 1

    def test_an_unreadable_signature_is_counted_as_ambiguous_kind(self, store):
        Log(store).baseline({"flags.stable": 1}, 0)
        stats = store.rebuild_writers()
        (row,) = store.rows("SELECT * FROM flag_writers")
        assert row["status"] == "ambiguous_kind" and row["kind"] is None
        assert (stats.passes, stats.ambiguous_kind, stats.ambiguous_version) == (1, 1, 0)
        assert (stats.cli, stats.desktop) == (0, 0)

    def test_a_headless_pass_is_stored_and_counted_as_its_own_kind(self, store):
        seed_session(store, "run", "sdk-cli", [("mr", 0.02, V)])  # 1.2 s after the pass
        state = {k: v for k, v in HEADLESS_SIGNATURE.items() if v is not ABSENT}
        Log(store).baseline(state | {"flags.stable": 1}, 0)
        stats = store.rebuild_writers()
        (row,) = store.rows("SELECT * FROM flag_writers")
        assert (row["kind"], row["version"], row["how"]) == ("headless", V, "launch")
        assert (stats.cli, stats.desktop, stats.headless) == (0, 0, 1)

    def test_a_kind_without_a_version_is_counted_as_unresolved(self, store):
        Log(store).baseline(sig_state("cli"), 0)  # no session, no request, no clients
        stats = store.rebuild_writers()
        (row,) = store.rows("SELECT * FROM flag_writers")
        assert row["status"] == "ambiguous_version" and row["kind"] == "cli"
        assert row["version"] is None and row["how"] is None
        assert row["votes"] == "cli=12 desktop=0"
        assert (stats.passes, stats.ambiguous_version, stats.cli) == (1, 1, 0)

    def test_an_undo_within_ten_minutes_is_stored_as_a_flap_pair_and_counted(self, store):
        seed_session(store, "term", "cli", [("mc", -10, V)])
        log = Log(store)
        log.baseline(sig_state("cli", knob=0), 0)
        log.pass_(sig_state("cli", knob=1), 60, clients=f"cli {V}")
        log.pass_(sig_state("cli", knob=0), 64, clients=f"cli {V}")
        stats = store.rebuild_writers()
        rows = [
            tuple(r)
            for r in store.rows(
                "SELECT ts, key, old_json, new_json, status FROM client_flag_changes ORDER BY ts"
            )
        ]
        assert rows == [
            (iso(60), "flags.knob", "0", "1", "flap"),
            (iso(64), "flags.knob", "1", "0", "flap"),
        ]  # fmt: skip
        assert stats.flaps == 2

    def test_a_long_log_rebuilds_in_full(self, store):
        seed_session(store, "term", "cli", [("mc", -10, V)])
        log = Log(store)
        log.baseline(sig_state("cli", n=0), 0)
        for i in range(1, 201):
            log.pass_(sig_state("cli", n=i), i * 60, clients=f"cli {V}")
        stats = store.rebuild_writers()
        assert (stats.passes, stats.cli) == (201, 201)
        assert len(table(store, "client_flag_changes")) == 200


# ------------------------------------------------------------------ replace_writers


class TestReplaceWriters:
    def writers(self):
        both = "cli=12 desktop=0"
        change = (
            ProfileChange("flags.a", MISSING, "x", "server"),
            ProfileChange("flags.b", None, False, "flap"),
        )
        return [
            Writer(iso(0), 0, "assigned", "desktop", V, "only", "cli=0 desktop=12",
                   None, iso(0), None),
            Writer(iso(10), 5, "assigned", "cli", V, "running", both, iso(0), iso(10), change),
            Writer(iso(20), 9, "assigned", "cli", V, "running", both, iso(10), iso(10), ()),
            Writer(iso(30), 12, "ambiguous_kind", None, None, None, "cli=5 desktop=4",
                   None, None, None),
        ]  # fmt: skip

    def test_rows_hold_every_writer_field_and_encode_changes_like_events(self, store):
        store.replace_writers(self.writers())
        rows = {r["ts"]: tuple(r) for r in store.rows("SELECT * FROM flag_writers")}
        assert rows[iso(0)] == (
            iso(0), 0, "assigned", "desktop", V, "only", "cli=0 desktop=12", None, iso(0), None,
        )  # fmt: skip
        assert rows[iso(10)][9] == 2 and rows[iso(20)][9] == 0
        assert rows[iso(30)] == (
            iso(30), 12, "ambiguous_kind", None, None, None, "cli=5 desktop=4", None, None, None,
        )  # fmt: skip
        changes = [tuple(r) for r in store.rows("SELECT * FROM client_flag_changes ORDER BY key")]
        assert changes == [
            (iso(10), "cli", V, iso(0), "flags.a", None, '"x"', "server"),
            (iso(10), "cli", V, iso(0), "flags.b", "null", "false", "flap"),
        ]  # SQL NULL is absent; the text 'null' is a null value

    def test_the_stats_count_rows_by_status_kind_and_flap(self, store):
        stats = store.replace_writers(self.writers())
        assert (stats.passes, stats.cli, stats.desktop) == (4, 2, 1)
        assert (stats.ambiguous_kind, stats.ambiguous_version, stats.flaps) == (1, 0, 1)

    def test_replacing_with_nothing_empties_both_tables(self, store):
        store.replace_writers(self.writers())
        stats = store.replace_writers([])
        assert table(store, "flag_writers") == [] and table(store, "client_flag_changes") == []
        assert stats.passes == 0

    def test_a_failure_part_way_leaves_the_old_rows_in_place(self, store):
        store.replace_writers(self.writers())
        before = (table(store, "flag_writers"), table(store, "client_flag_changes"))
        bad = [
            Writer(iso(50), 1, "assigned", "cli", V, "only", "", iso(40), iso(50),
                   (ProfileChange("flags.a", 1, object(), "server"),)),
        ]  # fmt: skip
        with pytest.raises(Exception):  # noqa: B017  # which one is the implementation's business
            store.replace_writers(bad)
        assert (table(store, "flag_writers"), table(store, "client_flag_changes")) == before


# ------------------------------------------------------------------ cgw ingest

WRITERS_LINE = re.compile(
    r"^writers: \d+ passes \(cli \d+, desktop \d+, headless \d+\), \d+ ambiguous kind, "
    r"\d+ unresolved version, \d+ flaps$",
    re.M,
)


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude" / "projects").mkdir(parents=True)
    db = tmp_path / "cgw.db"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CGW_DB", str(db))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    return home, db


class TestIngest:
    def test_ingest_rebuilds_after_resolving_ties(self, env, monkeypatch):
        home, db = env
        calls: list[str] = []
        real_ties, real_rebuild = Store.resolve_ties, Store.rebuild_writers

        def ties(self):
            calls.append("resolve_ties")
            return real_ties(self)

        def rebuild(self):
            calls.append("rebuild_writers")
            return real_rebuild(self)

        monkeypatch.setattr(Store, "resolve_ties", ties)
        monkeypatch.setattr(Store, "rebuild_writers", rebuild)
        run_ingest(home / ".claude" / "projects", db)
        assert calls == ["resolve_ties", "rebuild_writers"]

    def test_ingest_stats_carry_the_writer_stats(self, env):
        home, db = env
        with Store(db) as s:
            seed_interleaved(s)
        stats = run_ingest(home / ".claude" / "projects", db)
        assert (stats.writers.passes, stats.writers.cli, stats.writers.desktop) == (8, 4, 4)
        assert (stats.writers.ambiguous_kind, stats.writers.ambiguous_version) == (0, 0)
        assert stats.writers.flaps == 0

    def test_the_cli_prints_the_writers_line(self, env, capsys):
        _, db = env
        with Store(db) as s:
            seed_interleaved(s)
        assert main(["ingest"]) == 0
        out = capsys.readouterr().out
        assert (
            "writers: 8 passes (cli 4, desktop 4, headless 0), "
            "0 ambiguous kind, 0 unresolved version, 0 flaps" in out.splitlines()
        )

    def test_the_line_is_printed_with_zeros_on_a_database_without_flags(self, env, capsys):
        assert main(["ingest"]) == 0
        line = WRITERS_LINE.search(capsys.readouterr().out)
        assert line and line.group(0) == (
            "writers: 0 passes (cli 0, desktop 0, headless 0), "
            "0 ambiguous kind, 0 unresolved version, 0 flaps"
        )

    def test_the_rebuild_runs_on_a_second_ingest_that_reads_nothing_and_sees_new_events(self, env):
        home, db = env
        projects = home / ".claude" / "projects"
        with Store(db) as s:
            log = seed_interleaved(s)
        first = run_ingest(projects, db)
        assert first.writers.passes == 8
        with Store(db) as s:
            log.store = s
            log.pass_(sig_state("desktop", knob=7), 240)
        second = run_ingest(projects, db)
        assert second.files_opened == 0
        assert second.writers.passes == 9
        with Store(db) as s:
            assert len(table(s, "flag_writers")) == 9

    def test_two_ingests_leave_identical_tables_and_untouched_events(self, env):
        home, db = env
        projects = home / ".claude" / "projects"
        with Store(db) as s:
            seed_interleaved(s)
            before = events_snapshot(s)
        run_ingest(projects, db)
        with Store(db) as s:
            tables = (table(s, "flag_writers"), table(s, "client_flag_changes"))
        run_ingest(projects, db)
        with Store(db) as s:
            assert (table(s, "flag_writers"), table(s, "client_flag_changes")) == tables
            assert events_snapshot(s) == before
        assert tables[0] and tables[1]


# ------------------------------------------------------------------ review fixes


def seed_empty_first(store: Store) -> None:
    """The cache was empty when first seen, so every baseline key changed in the first pass."""
    store.commit("flags", {}, [], ts=iso(0), markers={"seen.flags": "1"})
    new = sig_state("cli")
    store.commit("flags", new, diff_states({}, new), ts=iso(60), attribution="server")


class TestBaselineBeforeFirstPass:
    def test_no_baseline_row_when_nothing_is_strictly_earlier(self, store):
        seed_empty_first(store)
        store.rebuild_writers()  # used to raise IntegrityError: baseline and pass shared a ts
        rows = store.rows("SELECT ts, watermark FROM flag_writers")
        assert [(r["ts"], r["watermark"] > 0) for r in rows] == [(iso(60), True)]

    def test_the_collector_start_gives_the_baseline_a_time_before_the_pass(self, store):
        seed_empty_first(store)
        store.start_run()
        store._conn.execute("UPDATE collector_runs SET started_at = ?", (iso(30),))
        store.rebuild_writers()
        rows = store.rows("SELECT ts FROM flag_writers ORDER BY ts")
        assert [r["ts"] for r in rows] == [iso(30), iso(60)]

    def test_rebuild_twice_still_works(self, store):
        seed_empty_first(store)
        store.rebuild_writers()
        store.rebuild_writers()

    def test_ingest_survives_the_collision_case(self, env):
        home, db = env
        with Store(db) as s:
            seed_empty_first(s)
        for _ in range(2):
            stats = run_ingest(home / ".claude" / "projects", db)
            assert stats.writers.passes == 1 and not stats.writers_failed


class TestRebuildFailureInIngest:
    def _seed(self, env):
        home, db = env
        with Store(db) as s:
            seed_interleaved(s)
        run_ingest(home / ".claude" / "projects", db)
        with Store(db) as s:
            return (table(s, "flag_writers"), table(s, "client_flag_changes"))

    def test_a_failed_rebuild_is_logged_and_keeps_the_old_tables_and_the_facts(
        self, env, monkeypatch, caplog
    ):
        home, db = env
        before = self._seed(env)
        session = home / ".claude" / "projects" / "p" / "s1.jsonl"
        session.parent.mkdir(parents=True)
        session.write_text(
            '{"type":"user","uuid":"u1","sessionId":"s1","timestamp":"2026-12-10T10:00:00.000Z",'
            '"message":{"role":"user","content":"hi"}}\n'
        )

        def boom(*a, **k):
            raise RuntimeError("kaboom")

        monkeypatch.setattr(store_mod, "assign_writers", boom)
        with caplog.at_level("ERROR"):
            stats = run_ingest(home / ".claude" / "projects", db)
        assert stats.writers_failed
        assert "kaboom" in caplog.text and "Traceback" in caplog.text
        with Store(db) as s:
            assert (table(s, "flag_writers"), table(s, "client_flag_changes")) == before
            assert s.rows("SELECT COUNT(*) FROM transcript_files")[0][0] >= 1

    def test_the_cli_exits_zero_and_says_so(self, env, monkeypatch, capsys):
        self._seed(env)
        monkeypatch.setattr(
            store_mod, "assign_writers", lambda *a, **k: (_ for _ in ()).throw(ValueError("x"))
        )
        assert main(["ingest"]) == 0
        assert "writers: rebuild failed (see log)" in capsys.readouterr().out.splitlines()

    def test_replace_writers_rolls_back_on_an_insert_error(self, store):
        seed_interleaved(store)
        store.rebuild_writers()
        before = (table(store, "flag_writers"), table(store, "client_flag_changes"))
        row = Writer(iso(1), 1, "not_a_fetch", None, None, None, "", None, None, None)
        with pytest.raises(sqlite3.IntegrityError):
            store.replace_writers([row, row])
        assert (table(store, "flag_writers"), table(store, "client_flag_changes")) == before


class TestOneSnapshot:
    def test_a_pass_committed_between_the_reads_does_not_reach_the_baseline(self, db):
        with Store(db) as s:
            log = Log(s)
            log.baseline(sig_state("cli", knob=0), 0)
            log.pass_(sig_state("cli", knob=1), 60)
            expected = s.writer_inputs()

        class Racy(Store):
            fired = False

            def query_events(self, **kw):
                events = super().query_events(**kw)
                if not Racy.fired:
                    Racy.fired = True
                    with Store(db) as other:
                        cur = other.load_state("flags")
                        new = {**cur, "flags.fresh": 2}
                        other.commit(
                            "flags", new, diff_states(cur, new), ts=iso(90), attribution="server"
                        )
                return events

        with Racy(db) as racy:
            got = racy.writer_inputs()
        assert Racy.fired
        assert got.baseline == expected.baseline
        assert [p.ts for p in got.passes] == [p.ts for p in expected.passes]


class TestWatermarkOrder:
    def test_a_clock_step_back_keeps_passes_in_id_order(self, store):
        log = Log(store)
        log.baseline(sig_state("cli", knob=0), 0)
        log.pass_(sig_state("cli", knob=1), 60)
        log.pass_(sig_state("cli", knob=2), 30)  # ids later, ts earlier
        inputs = store.writer_inputs()
        assert [p.ts for p in inputs.passes] == [iso(60), iso(30)]
        assert [p.watermark for p in inputs.passes] == sorted(p.watermark for p in inputs.passes)
        assert inputs.baseline == sig_state("cli", knob=0)
        store.rebuild_writers()
        rows = store.rows("SELECT ts, status, prev_ts FROM flag_writers ORDER BY watermark")
        assert [r["ts"] for r in rows] == [iso(0), iso(60), iso(30)]
        assert rows[2]["prev_ts"] == iso(60)
