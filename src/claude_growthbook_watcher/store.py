"""SQLite storage: the last flat state per source, plus an append-only event log.

Only diffs are stored, never a snapshot per write: Claude Code rewrites its 300 KB
``~/.claude.json`` many times per session, almost always for keys we do not track.
"""

import json
import os
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

from .diff import MISSING, Change
from .sqlite_setup import connect_reader, connect_writer, write

SCHEMA_VERSION = 1

# One statement per entry, executed inside the migration transaction. Not executescript():
# pysqlite commits any open transaction before running a script, which would silently end it.
_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS meta (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS state (
        source     TEXT NOT NULL,
        key        TEXT NOT NULL,
        value_json TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (source, key)
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        ts          TEXT NOT NULL,
        source      TEXT NOT NULL,
        key         TEXT NOT NULL,
        old_json    TEXT,
        new_json    TEXT,
        cc_version  TEXT,
        fetched_at  TEXT,
        attribution TEXT NOT NULL,
        detail      TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS events_ts  ON events (ts)",
    "CREATE INDEX IF NOT EXISTS events_key ON events (key)",
)


@dataclass(frozen=True)
class Event:
    id: int
    ts: str
    source: str
    key: str
    old: Any
    new: Any
    cc_version: str | None
    fetched_at: str | None
    attribution: str
    detail: str | None


def default_db_path() -> Path:
    """``$CGW_DB``, else ``$XDG_DATA_HOME``, else ``~/.local/share``."""
    override = os.environ.get("CGW_DB")
    if override:
        return Path(override)
    data_home = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(data_home) / "claude-growthbook-watcher" / "cgw.db"


class Store:
    """The event log and last-known state.

    ``read_only=True`` opens the database without ever taking the write lock, for ``cgw report``
    running alongside ``cgw watch``.
    """

    def __init__(self, path: Path | str, *, read_only: bool = False) -> None:
        self.path = Path(path)
        self.read_only = read_only
        self._conn = connect_reader(self.path) if read_only else connect_writer(self.path)
        self._conn.row_factory = sqlite3.Row
        try:
            self._check_version() if read_only else self._migrate()
        except BaseException:
            self._conn.close()  # otherwise a rejected open leaks the connection
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._conn.close()

    def latest_event_id(self) -> int:
        """The highest event id, or 0 when there are none."""
        row = self._conn.execute("SELECT COALESCE(MAX(id), 0) AS id FROM events").fetchone()
        return int(row["id"])

    def schema_version(self) -> int:
        row = self._conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        return int(row["value"]) if row else 0

    def get_marker(self, key: str) -> str | None:
        """A small durable value kept beside the state, e.g. the last fetch time we saw.

        Markers exist because some facts must survive a restart but must not be diffed: the flag
        cache's fetch time moves on every fetch, so tracking it as state would emit an event each
        time Claude Code talked to the server, and losing it on restart mislabels the next change
        as a server push.
        """
        row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def load_state(self, source: str) -> dict[str, Any]:
        rows = self._conn.execute(
            "SELECT key, value_json FROM state WHERE source = ?", (source,)
        ).fetchall()
        return {row["key"]: json.loads(row["value_json"]) for row in rows}

    def commit(
        self,
        source: str,
        new_state: dict[str, Any],
        changes: Sequence[Change],
        *,
        ts: str,
        cc_version: str | None = None,
        fetched_at: str | None = None,
        attribution: str = "unknown",
        detail: str | None = None,
        markers: dict[str, str] | None = None,
    ) -> int:
        """Write ``changes`` as events and replace ``source``'s state, in one transaction.

        Pass ``changes=[]`` to record a baseline without emitting events (first run for a source).
        Returns the number of events written.
        """
        with write(self._conn) as conn:
            cursor = conn.cursor()
            self._insert_events(
                cursor,
                source,
                changes,
                ts=ts,
                cc_version=cc_version,
                fetched_at=fetched_at,
                attribution=attribution,
                detail=detail,
            )
            self._replace_state(cursor, source, new_state, ts)
            if markers:
                # In the same transaction, so a marker can never claim a state we failed to write.
                cursor.executemany(
                    "INSERT INTO meta (key, value) VALUES (?, ?) "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                    sorted(markers.items()),
                )
        return len(changes)

    def query_events(
        self,
        *,
        source: str | None = None,
        key_glob: str | None = None,
        since: str | None = None,
        after_id: int | None = None,
        limit: int | None = None,
    ) -> list[Event]:
        """Events newest first, optionally filtered."""
        sql = "SELECT * FROM events"
        clauses, params = [], []
        if source is not None:
            clauses.append("source = ?")
            params.append(source)
        if after_id is not None:
            # Identity, not position: "the N newest rows" is not the same set as "the rows this
            # pass wrote" once another process can write too.
            clauses.append("id > ?")
            params.append(after_id)
        if key_glob is not None:
            clauses.append("key GLOB ?")
            params.append(key_glob)
        if since is not None:
            clauses.append("ts >= ?")
            params.append(since)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY ts DESC, id DESC"
        if limit is not None:
            if limit < 0:
                raise ValueError(f"limit must not be negative, got {limit}")
            sql += " LIMIT ?"
            params.append(limit)
        return [_as_event(row) for row in self._conn.execute(sql, params)]

    def _migrate(self) -> None:
        # Opening an already-current database must not take the write lock: otherwise every
        # `cgw report` would queue behind, or time out against, a `cgw watch` commit.
        try:
            found: int | None = self.schema_version()
        except sqlite3.OperationalError:
            found = None  # no meta table: a fresh or empty file
        if found is not None:
            self._check_version(found)
            if found == SCHEMA_VERSION:
                return
        with write(self._conn):
            for statement in _SCHEMA:
                self._conn.execute(statement)
            found = self.schema_version()
            self._check_version(found)
            if found != SCHEMA_VERSION:
                self._conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('schema_version', ?) "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                    (str(SCHEMA_VERSION),),
                )

    def _check_version(self, found: int | None = None) -> None:
        found = self.schema_version() if found is None else found
        if found > SCHEMA_VERSION:
            raise RuntimeError(
                f"{self.path} has schema version {found}, newer than this build's "
                f"{SCHEMA_VERSION}; upgrade claude-growthbook-watcher."
            )

    def _insert_events(
        self,
        cursor: sqlite3.Cursor,
        source: str,
        changes: Iterable[Change],
        *,
        ts: str,
        cc_version: str | None,
        fetched_at: str | None,
        attribution: str,
        detail: str | None,
    ) -> None:
        cursor.executemany(
            "INSERT INTO events (ts, source, key, old_json, new_json, cc_version, fetched_at,"
            " attribution, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    ts,
                    source,
                    change.key,
                    _encode(change.old),
                    _encode(change.new),
                    cc_version,
                    fetched_at,
                    attribution,
                    detail,
                )
                for change in changes
            ],
        )

    def _replace_state(
        self, cursor: sqlite3.Cursor, source: str, new_state: dict[str, Any], ts: str
    ) -> None:
        """Make ``source``'s stored state equal ``new_state``, writing only the rows that differ.

        Derived from what is actually stored rather than from the caller's ``changes``, so the
        state stays right even if a caller passes a diff computed against a stale base. Deleting
        and reinserting all ~2,095 rows would also be correct, but this runs on every debounced
        write burst.
        """
        stored = {
            row["key"]: row["value_json"]
            for row in cursor.execute(
                "SELECT key, value_json FROM state WHERE source = ?", (source,)
            )
        }
        encoded = {key: json.dumps(value) for key, value in new_state.items()}
        cursor.executemany(
            "DELETE FROM state WHERE source = ? AND key = ?",
            [(source, key) for key in stored.keys() - encoded.keys()],
        )
        cursor.executemany(
            "INSERT INTO state (source, key, value_json, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (source, key) DO UPDATE SET value_json = excluded.value_json, "
            "updated_at = excluded.updated_at",
            [
                (source, key, value_json, ts)
                for key, value_json in encoded.items()
                if stored.get(key) != value_json
            ],
        )


def _encode(value: Any) -> str | None:
    """JSON text, or SQL ``NULL`` for an absent key.

    This is why absence is stored as ``NULL`` and a ``null`` value as the text ``'null'``: the two
    must stay distinguishable, and 18 live flags really are ``null``.
    """
    return None if value is MISSING else json.dumps(value)


def _decode(value: str | None) -> Any:
    return MISSING if value is None else json.loads(value)


def _as_event(row: sqlite3.Row) -> Event:
    return Event(
        id=row["id"],
        ts=row["ts"],
        source=row["source"],
        key=row["key"],
        old=_decode(row["old_json"]),
        new=_decode(row["new_json"]),
        cc_version=row["cc_version"],
        fetched_at=row["fetched_at"],
        attribution=row["attribution"],
        detail=row["detail"],
    )
