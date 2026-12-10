"""The store keeps the last flat state per source and an append-only event log."""

import sqlite3

import pytest

from claude_growthbook_watcher.diff import MISSING, diff_states
from claude_growthbook_watcher.extract import extract_flags
from claude_growthbook_watcher.store import SCHEMA_VERSION, Store, default_db_path

TS = "2026-12-09T22:00:00+00:00"


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "sub" / "cgw.db") as s:
        yield s


class TestSchema:
    def test_creates_its_parent_directory(self, tmp_path):
        path = tmp_path / "nested" / "deeper" / "cgw.db"
        with Store(path):
            pass
        assert path.exists()

    def test_records_its_schema_version(self, store):
        assert store.schema_version() == SCHEMA_VERSION

    def test_reopening_an_existing_db_is_safe(self, tmp_path):
        path = tmp_path / "cgw.db"
        with Store(path) as s:
            s.commit("flags", {"a": 1}, [], ts=TS)
        with Store(path) as s:
            assert s.load_state("flags") == {"a": 1}


class TestState:
    def test_unknown_source_has_empty_state(self, store):
        assert store.load_state("flags") == {}

    def test_state_round_trips_every_json_type(self, store):
        state = {
            "b": True,
            "f": False,
            "n": None,
            "i": 64,
            "x": 0.05,
            "s": "off",
            "empty_obj": {},
            "empty_list": [],
            "list": ["agent", "http"],
        }
        store.commit("flags", state, [], ts=TS)
        assert store.load_state("flags") == state

    def test_commit_replaces_state_including_removals(self, store):
        store.commit("flags", {"a": 1, "b": 2}, [], ts=TS)
        store.commit("flags", {"a": 1}, [], ts=TS)
        assert store.load_state("flags") == {"a": 1}

    def test_sources_are_isolated(self, store):
        store.commit("flags", {"a": 1}, [], ts=TS)
        store.commit("settings", {"a": 2}, [], ts=TS)
        assert store.load_state("flags") == {"a": 1}
        assert store.load_state("settings") == {"a": 2}

    def test_baseline_commit_writes_no_events(self, store, flags_a):
        store.commit("flags", extract_flags(flags_a), [], ts=TS)
        assert store.query_events() == []


class TestEvents:
    def test_event_carries_the_change_and_its_metadata(self, store):
        changes = diff_states({"flags.x": False}, {"flags.x": True})
        store.commit(
            "flags",
            {"flags.x": True},
            changes,
            ts=TS,
            cc_version="2.1.9",
            fetched_at="2026-12-09T21:45:18+00:00",
            attribution="server",
            detail="fetch time advanced",
        )
        (event,) = store.query_events()
        assert (event.source, event.key, event.old, event.new) == ("flags", "flags.x", False, True)
        assert event.ts == TS
        assert event.cc_version == "2.1.9"
        assert event.fetched_at == "2026-12-09T21:45:18+00:00"
        assert event.attribution == "server"
        assert event.detail == "fetch time advanced"

    def test_absence_round_trips_as_missing_not_null(self, store):
        store.commit("flags", {"a": None}, diff_states({}, {"a": None}), ts=TS)
        store.commit("flags", {}, diff_states({"a": None}, {}), ts="2026-12-09T23:00:00+00:00")
        removed, added = store.query_events()  # newest first
        assert added.old is MISSING and added.new is None
        assert removed.old is None and removed.new is MISSING

    def test_structured_values_round_trip(self, store):
        changes = diff_states({"a": ["x"]}, {"a": ["x", "y"]})
        store.commit("flags", {"a": ["x", "y"]}, changes, ts=TS)
        (event,) = store.query_events()
        assert event.old == ["x"] and event.new == ["x", "y"]

    def test_events_are_append_only_across_commits(self, store):
        store.commit("flags", {"a": 1}, diff_states({}, {"a": 1}), ts=TS)
        store.commit("flags", {"a": 2}, diff_states({"a": 1}, {"a": 2}), ts=TS)
        assert len(store.query_events()) == 2

    def test_optional_metadata_defaults_to_unknown_attribution(self, store):
        store.commit("flags", {"a": 1}, diff_states({}, {"a": 1}), ts=TS)
        (event,) = store.query_events()
        assert event.attribution == "unknown"
        assert event.cc_version is None
        assert event.fetched_at is None


class TestQuery:
    @pytest.fixture
    def filled(self, store):
        store.commit(
            "flags",
            {"flags.velvet_hammer": True, "flags.other": 1},
            diff_states({}, {"flags.velvet_hammer": True, "flags.other": 1}),
            ts="2026-12-01T00:00:00+00:00",
        )
        store.commit(
            "settings",
            {"model": "claude-opus-5"},
            diff_states({}, {"model": "claude-opus-5"}),
            ts="2026-12-08T00:00:00+00:00",
        )
        return store

    def test_newest_first(self, filled):
        assert filled.query_events()[0].source == "settings"

    def test_filter_by_source(self, filled):
        assert {e.source for e in filled.query_events(source="flags")} == {"flags"}

    def test_filter_by_key_glob(self, filled):
        events = filled.query_events(key_glob="flags.velvet*")
        assert [e.key for e in events] == ["flags.velvet_hammer"]

    def test_filter_by_since(self, filled):
        events = filled.query_events(since="2026-12-05T00:00:00+00:00")
        assert [e.source for e in events] == ["settings"]

    def test_limit_applies_to_the_newest(self, filled):
        events = filled.query_events(limit=1)
        assert len(events) == 1 and events[0].source == "settings"

    def test_limit_zero_returns_nothing(self, filled):
        assert filled.query_events(limit=0) == []

    def test_a_negative_limit_is_rejected(self, filled):
        # SQLite reads a negative LIMIT as "unlimited", the opposite of what a caller would mean.
        with pytest.raises(ValueError):
            filled.query_events(limit=-1)


def _explode(*args, **kwargs):
    raise sqlite3.Error("boom")


class TestDurability:
    def test_a_failure_after_the_events_are_written_rolls_them_back(self, store, monkeypatch):
        """The events go in first, so only a failure in the *second* write proves the rollback.

        Failing in _insert_events would pass even with no transaction at all, because nothing has
        been written yet at that point.
        """
        store.commit("flags", {"a": 1}, [], ts=TS)
        changes = diff_states({"a": 1}, {"a": 2})
        monkeypatch.setattr(store, "_replace_state", _explode)
        with pytest.raises(sqlite3.Error):
            store.commit("flags", {"a": 2}, changes, ts=TS)
        assert store.query_events() == []
        assert store.load_state("flags") == {"a": 1}

    def test_a_failure_before_any_write_leaves_everything_alone(self, store, monkeypatch):
        store.commit("flags", {"a": 1}, [], ts=TS)
        monkeypatch.setattr(store, "_insert_events", _explode)
        with pytest.raises(sqlite3.Error):
            store.commit("flags", {"a": 2}, diff_states({"a": 1}, {"a": 2}), ts=TS)
        assert store.load_state("flags") == {"a": 1}
        assert store.query_events() == []

    def test_the_connection_is_usable_after_a_rolled_back_commit(self, store, monkeypatch):
        monkeypatch.setattr(store, "_replace_state", _explode)
        with pytest.raises(sqlite3.Error):
            store.commit("flags", {"a": 1}, diff_states({}, {"a": 1}), ts=TS)
        monkeypatch.undo()
        store.commit("flags", {"a": 1}, diff_states({}, {"a": 1}), ts=TS)
        assert store.load_state("flags") == {"a": 1}


class TestStateWritesAreMinimal:
    def test_only_changed_rows_are_rewritten(self, store):
        store.commit("flags", {"a": 1, "b": 2}, [], ts=TS)
        later = "2026-12-10T00:00:00+00:00"
        store.commit("flags", {"a": 1, "b": 3}, diff_states({"b": 2}, {"b": 3}), ts=later)
        rows = dict(
            store._conn.execute(  # noqa: SLF001 - asserting on storage, not behaviour
                "SELECT key, updated_at FROM state WHERE source = 'flags'"
            ).fetchall()
        )
        assert rows == {"a": TS, "b": later}

    def test_absence_and_null_are_distinct_in_sql_not_just_in_python(self, store):
        store.commit("flags", {"a": None}, diff_states({}, {"a": None}), ts=TS)
        store.commit("flags", {}, diff_states({"a": None}, {}), ts=TS)
        rows = store._conn.execute(  # noqa: SLF001
            "SELECT old_json, new_json FROM events ORDER BY id"
        ).fetchall()
        assert [tuple(row) for row in rows] == [(None, "null"), ("null", None)]


class TestConcurrency:
    def test_opening_a_current_database_takes_no_write_lock(self, tmp_path):
        """A report must not queue behind a watch commit just to open the file."""
        path = tmp_path / "cgw.db"
        with Store(path) as writer:
            writer.commit("flags", {"a": 1}, [], ts=TS)
            writer._conn.execute("BEGIN IMMEDIATE")  # noqa: SLF001 - hold the write lock
            try:
                with Store(path) as second:
                    assert second.schema_version() == SCHEMA_VERSION
            finally:
                writer._conn.execute("ROLLBACK")  # noqa: SLF001

    def test_a_reader_sees_committed_data_while_a_writer_holds_the_lock(self, tmp_path):
        path = tmp_path / "cgw.db"
        with Store(path) as writer:
            writer.commit("flags", {"a": 1}, diff_states({}, {"a": 1}), ts=TS)
            writer._conn.execute("BEGIN IMMEDIATE")  # noqa: SLF001
            try:
                with Store(path, read_only=True) as reader:
                    assert reader.load_state("flags") == {"a": 1}
                    assert len(reader.query_events()) == 1
            finally:
                writer._conn.execute("ROLLBACK")  # noqa: SLF001

    def test_a_reader_cannot_write(self, tmp_path):
        path = tmp_path / "cgw.db"
        with Store(path):
            pass
        with Store(path, read_only=True) as reader, pytest.raises(sqlite3.OperationalError):
            reader.commit("flags", {"a": 1}, [], ts=TS)

    def test_a_reader_does_not_create_a_missing_database(self, tmp_path):
        path = tmp_path / "absent.db"
        with pytest.raises(sqlite3.OperationalError):
            Store(path, read_only=True)
        assert not path.exists()


class TestDefaultPath:
    def test_honours_cgw_db_override(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CGW_DB", str(tmp_path / "custom.db"))
        assert default_db_path() == tmp_path / "custom.db"

    def test_falls_back_to_xdg_data_home(self, monkeypatch, tmp_path):
        monkeypatch.delenv("CGW_DB", raising=False)
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
        assert default_db_path() == tmp_path / "claude-growthbook-watcher" / "cgw.db"

    def test_defaults_under_local_share(self, monkeypatch, tmp_path):
        monkeypatch.delenv("CGW_DB", raising=False)
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        expected = tmp_path / ".local" / "share" / "claude-growthbook-watcher" / "cgw.db"
        assert default_db_path() == expected
