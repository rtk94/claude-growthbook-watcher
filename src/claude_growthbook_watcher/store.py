"""SQLite storage: the last flat state per source, plus an append-only event log.

Only diffs are stored, never a snapshot per write: Claude Code rewrites its 300 KB
``~/.claude.json`` many times per session, almost always for keys we do not track.
"""

import json
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

from .clients import parse_clients
from .diff import MISSING, Change
from .paths import default_db_path as default_db_path  # re-exported: cli, tests
from .records import Facts
from .sqlite_setup import connect_reader, connect_writer, write
from .times import utc_iso
from .views import statements as _view_statements
from .writers import (
    ENTRYPOINT_KINDS,
    RECENT_PROFILE,
    Activity,
    FlagPass,
    SessionStart,
    Writer,
    assign_writers,
)

SCHEMA_VERSION = 7

# One tuple of statements per schema version, all above the version found run inside one
# transaction. Not executescript(): pysqlite commits any open transaction before running a script,
# which would silently end it. Version 2 only adds tables and indexes, so a still-running version-1
# build keeps working against a migrated database.
_V1 = (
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

_V2 = (
    """
    CREATE TABLE IF NOT EXISTS sessions (
        session_id TEXT PRIMARY KEY, project TEXT, entrypoint TEXT,
        derived_from TEXT, derived_via TEXT,
        cost_usd REAL, lines_added INTEGER, lines_removed INTEGER,
        api_duration_ms INTEGER, tool_duration_ms INTEGER
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE IF NOT EXISTS requests (
        message_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, agent_id TEXT, ts TEXT NOT NULL,
        model TEXT NOT NULL, requested_model TEXT, effort TEXT, per_turn_effort TEXT,
        cc_version TEXT, stop_reason TEXT,
        input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
        cache_write_tokens INTEGER, cache_write_1h_tokens INTEGER, thinking_tokens INTEGER,
        web_searches INTEGER, web_fetches INTEGER, thinking_ms INTEGER, request_ref TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS requests_session ON requests (session_id, ts)",
    "CREATE INDEX IF NOT EXISTS requests_ts ON requests (ts)",
    """
    CREATE TABLE IF NOT EXISTS tool_calls (
        tool_use_id TEXT PRIMARY KEY, message_id TEXT NOT NULL, session_id TEXT NOT NULL,
        agent_id TEXT, ts TEXT NOT NULL, name TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS tool_calls_session ON tool_calls (session_id)",
    """
    CREATE TABLE IF NOT EXISTS tool_results (
        tool_use_id TEXT PRIMARY KEY, ts TEXT NOT NULL, is_error INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS marks (
        uuid TEXT PRIMARY KEY, session_id TEXT NOT NULL, agent_id TEXT, ts TEXT NOT NULL,
        kind TEXT NOT NULL, data_json TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS marks_session ON marks (session_id, kind)",
    """
    CREATE TABLE IF NOT EXISTS transcript_files (
        path TEXT PRIMARY KEY, dev INTEGER, inode INTEGER, size INTEGER, mtime_ns INTEGER,
        offset INTEGER NOT NULL DEFAULT 0, ingested_at TEXT, missing_since TEXT
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE IF NOT EXISTS collector_runs (
        id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, alive_at TEXT NOT NULL,
        startup_flag_events INTEGER, reconstructed INTEGER NOT NULL DEFAULT 0
    )
    """,
)


# Stage B: tie side table, flag-join views and (in `_migrate`) the seeded run.
# Tied copies (ADR 0003, "Known limitation"): every session that holds a copy of a key at the
# stored row's ts, with the copy itself, so the earliest-starting session can be given the row after
# an ingest without re-reading any transcript. `row_json` is the table's columns: ids, enums and
# numbers, never text.
_V3 = (
    # An index for the watermark lookup in the views: newest flag event at or before a time.
    "CREATE INDEX IF NOT EXISTS events_flags_ts ON events (source, ts, id)",
    # Ties already stored by a version 2 build were never settled and incremental ingest would
    # never re-read them: forget the offsets so the next ingest does (it is idempotent).
    "UPDATE transcript_files SET offset = 0, size = NULL, mtime_ns = NULL",
    """
    CREATE TABLE IF NOT EXISTS tie_alternatives (
        tbl TEXT NOT NULL, key TEXT NOT NULL, session_id TEXT NOT NULL, ts TEXT NOT NULL,
        row_json TEXT NOT NULL, PRIMARY KEY (tbl, key, session_id)
    ) WITHOUT ROWID
    """,
    *_view_statements(),
)

# Stage C: the settings each request was sent with. The offsets are forgotten, as in version 3, so
# the next ingest re-reads every transcript and yields the api-request rows it never looked at.
_V4 = (
    """
    CREATE TABLE IF NOT EXISTS request_configs (
        request_ref TEXT PRIMARY KEY, ts TEXT NOT NULL, session_id TEXT NOT NULL, model TEXT,
        max_tokens INTEGER, effort TEXT, thinking_type TEXT, thinking_display TEXT,
        thinking_budget INTEGER, betas_json TEXT, context_edits_json TEXT,
        safeguards_count INTEGER, config_hash TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS request_configs_session ON request_configs (session_id, ts)",
    "UPDATE transcript_files SET offset = 0, size = NULL, mtime_ns = NULL",
)

# ADR 0006: who wrote each flag pass. Derived tables, rebuilt whole by `cgw ingest`; no transcript
# fact is new, so the offsets are left alone. The views are recreated here (they are only ever
# created by a migration) so that they gain their client columns (stage 3).
_V5 = (
    """
    CREATE TABLE IF NOT EXISTS flag_writers (
        ts TEXT PRIMARY KEY, watermark INTEGER NOT NULL, status TEXT NOT NULL, kind TEXT,
        version TEXT, how TEXT, votes TEXT, prev_ts TEXT, state_ts TEXT, changes INTEGER
    ) WITHOUT ROWID
    """,
    "CREATE INDEX IF NOT EXISTS flag_writers_profile ON flag_writers (kind, version, ts)",
    """
    CREATE TABLE IF NOT EXISTS client_flag_changes (
        ts TEXT NOT NULL, kind TEXT NOT NULL, version TEXT NOT NULL, prev_ts TEXT NOT NULL,
        key TEXT NOT NULL, old_json TEXT, new_json TEXT, status TEXT NOT NULL,
        PRIMARY KEY (ts, key)
    ) WITHOUT ROWID
    """,
    # The views look runs up by start time for every row.
    "CREATE INDEX IF NOT EXISTS collector_runs_started ON collector_runs (started_at)",
    *_view_statements(),
)

# Issue #31: only the views change (a faster `flag_passes_during`, same values).
_V6 = _view_statements()

# Issue #47: `sdk-cli` sessions map to the kind `headless`; the views hold that mapping.
_V7 = _view_statements()

_MIGRATIONS = (_V1, _V2, _V3, _V4, _V5, _V6, _V7)

# Ownership upserts (ADR 0003 section 2): the stored row is replaced, whole, only by a copy with a
# strictly earlier ts, or the same ts and a smaller session id. Order-independent and idempotent.
_REQUEST_COLUMNS = (
    "message_id", "session_id", "agent_id", "ts", "model", "requested_model", "effort",
    "per_turn_effort", "cc_version", "stop_reason", "input_tokens", "output_tokens",
    "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens", "thinking_tokens",
    "web_searches", "web_fetches", "thinking_ms", "request_ref",
)  # fmt: skip
_TOOL_CALL_COLUMNS = ("tool_use_id", "message_id", "session_id", "agent_id", "ts", "name")
_MARK_COLUMNS = ("uuid", "session_id", "agent_id", "ts", "kind", "data_json")
_RESULT_COLUMNS = ("tool_use_id", "ts", "is_error")
_CONFIG_COLUMNS = (
    "request_ref", "ts", "session_id", "model", "max_tokens", "effort", "thinking_type",
    "thinking_display", "thinking_budget", "betas_json", "context_edits_json", "safeguards_count",
    "config_hash",
)  # fmt: skip
_SESSION_COLUMNS = (
    "session_id", "project", "entrypoint", "derived_from", "derived_via", "cost_usd",
    "lines_added", "lines_removed", "api_duration_ms", "tool_duration_ms",
)  # fmt: skip
# Columns a row of that table must carry; the rest default to NULL.
_REQUIRED = {
    "requests": ("message_id", "session_id", "ts", "model"),
    "tool_calls": ("tool_use_id", "message_id", "session_id", "ts", "name"),
    "marks": ("uuid", "session_id", "ts", "kind"),
    "tool_results": ("tool_use_id", "ts"),
    "request_configs": ("request_ref", "session_id", "ts"),
}
_EARLIER_WITH_SESSION = (
    "excluded.ts < {t}.ts OR (excluded.ts = {t}.ts AND excluded.session_id < {t}.session_id)"
)
# tool_results carry no session id, so a tie on ts is settled by outcome: an error beats a success
# beats an unknown. Arbitrary, but identical whichever copy arrives first.
_EARLIER_WITH_OUTCOME = (
    "excluded.ts < {t}.ts OR (excluded.ts = {t}.ts "
    "AND COALESCE(excluded.is_error, -1) > COALESCE({t}.is_error, -1))"
)


def _ownership_upsert(table: str, columns: tuple[str, ...], key: str, rule: str) -> str:
    """Insert, or on a conflict let the earlier copy replace the stored one, whole.

    A copy of the *same* key, ts and session (one message id written as several records, or a
    re-read) is merged column by column instead, so the result does not depend on record order:
    a NULL never overwrites a value, and two different values resolve to the larger. The cost is
    that a parser fix can fill a NULL but never clear a stored value back to NULL.
    """
    plain = [c for c in columns if c != key]
    where = f"({rule.format(t=table)})"
    merge = {}
    if "session_id" in columns:
        same = f"excluded.ts = {table}.ts AND excluded.session_id = {table}.session_id"
        for c in plain:
            merge[c] = (
                f"CASE WHEN excluded.{c} IS NULL THEN {table}.{c} WHEN {table}.{c} IS NULL "
                f"THEN excluded.{c} ELSE max(excluded.{c}, {table}.{c}) END"
            )
        differs = " OR ".join(
            f"{merge[c]} IS NOT {table}.{c}" for c in plain if c not in ("ts", "session_id")
        )
        where += f" OR ({same} AND ({differs}))"
        updates = ", ".join(
            f"{c} = CASE WHEN {same} THEN {merge[c]} ELSE excluded.{c} END" for c in plain
        )
    else:
        updates = ", ".join(f"{c} = excluded.{c}" for c in plain)
    return (
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))}) "
        f"ON CONFLICT ({key}) DO UPDATE SET {updates} WHERE {where}"
    )


_UPSERTS = {
    "requests": _ownership_upsert(
        "requests", _REQUEST_COLUMNS, "message_id", _EARLIER_WITH_SESSION
    ),
    "tool_calls": _ownership_upsert(
        "tool_calls", _TOOL_CALL_COLUMNS, "tool_use_id", _EARLIER_WITH_SESSION
    ),
    "marks": _ownership_upsert("marks", _MARK_COLUMNS, "uuid", _EARLIER_WITH_SESSION),
    "tool_results": _ownership_upsert(
        "tool_results", _RESULT_COLUMNS, "tool_use_id", _EARLIER_WITH_OUTCOME
    ),
    "request_configs": _ownership_upsert(
        "request_configs", _CONFIG_COLUMNS, "request_ref", _EARLIER_WITH_SESSION
    ),
}

# Columns where the first value seen is kept (the entrypoint a session started with).
_FIRST_WINS = frozenset({"entrypoint"})

# Session facts arrive in pieces (project from the path, cost from cost-state, ancestry from
# derived-from), so a NULL never overwrites; a changed value does, and an equal one is not a write.
_SESSION_UPSERT = (
    f"INSERT INTO sessions ({', '.join(_SESSION_COLUMNS)}) "
    f"VALUES ({', '.join('?' * len(_SESSION_COLUMNS))}) ON CONFLICT (session_id) DO UPDATE SET "
    + ", ".join(
        f"{c} = COALESCE(sessions.{c}, excluded.{c})"
        if c in _FIRST_WINS
        else f"{c} = COALESCE(excluded.{c}, sessions.{c})"
        for c in _SESSION_COLUMNS[1:]
    )
    + " WHERE "
    + " OR ".join(
        f"(excluded.{c} IS NOT NULL AND sessions.{c} IS NULL)"
        if c in _FIRST_WINS
        else f"(excluded.{c} IS NOT NULL AND excluded.{c} IS NOT sessions.{c})"
        for c in _SESSION_COLUMNS[1:]
    )
)

_FILE_COLUMNS = ("path", "dev", "inode", "size", "mtime_ns", "offset")
_FILE_UPSERT = (
    "INSERT INTO transcript_files (path, dev, inode, size, mtime_ns, offset, ingested_at,"
    " missing_since) VALUES (?, ?, ?, ?, ?, ?, ?, NULL) ON CONFLICT (path) DO UPDATE SET "
    "dev = excluded.dev, inode = excluded.inode, size = excluded.size, "
    "mtime_ns = excluded.mtime_ns, offset = excluded.offset, "
    "ingested_at = excluded.ingested_at, missing_since = NULL"
)


@dataclass
class WriteTally:
    """Copies of one fact that collided during writes (ADR 0003 stage A verify).

    ``ties``: same key and ts as the stored row, but another session id (outcome). ``moved``: the
    stored row's session id changed because an earlier copy, or a tie's smaller id, arrived.
    """

    ties: int = 0
    moved: int = 0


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


@dataclass
class WriterInputs:
    """What :func:`assign_writers` replays: the log, the sessions and the request activity."""

    baseline_ts: str
    baseline: dict[str, Any]
    passes: list[FlagPass]
    sessions: list[SessionStart]
    activity: list[Activity]
    #: False when no time strictly before the first pass is known: ``flag_writers`` is keyed by
    #: ts, so a baseline row at a pass's own ts cannot exist. The baseline *state* is still the
    #: replay's starting cache and ``baseline_ts`` still anchors the activity window.
    baseline_row: bool = True


@dataclass
class WriterStats:
    """What a rebuild of ``flag_writers`` wrote."""

    passes: int = 0  # rows, the baseline and the `not_a_fetch` ones included
    cli: int = 0  # assigned rows
    desktop: int = 0
    headless: int = 0
    ambiguous_kind: int = 0
    ambiguous_version: int = 0
    flaps: int = 0  # change rows marked flap, so a pair counts 2


class Store:
    """The event log and last-known state.

    ``read_only=True`` opens the database without ever taking the write lock, for ``cgw report``
    running alongside ``cgw watch``.
    """

    def __init__(
        self, path: Path | str, *, read_only: bool = False, busy_timeout_ms: int | None = None
    ) -> None:
        self.path = Path(path)
        self.read_only = read_only
        self.tally = WriteTally()  # running totals over this connection's write_facts calls
        # Owner of each tied-table row before this ingest touched it, so `moved` counts net changes.
        self._owner_before: dict[tuple[str, str], str] = {}
        self._counted_moves: set[tuple[str, str]] = set()  # moved by a write that was counted
        self._sessions_before: dict[str, tuple | None] = {}
        self.uncounted_moves = 0  # net owner changes of the last `resolve_ties` no write counted
        # A shorter timeout is for readers that must answer fast (the status line); None keeps
        # the default.
        timeout = {} if busy_timeout_ms is None else {"busy_timeout_ms": busy_timeout_ms}
        self._conn = (
            connect_reader(self.path, **timeout)
            if read_only
            else connect_writer(self.path, **timeout)
        )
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

    def refine_events(self, ids: Sequence[int], attribution: str, detail: str | None) -> int:
        """Give a better cause to events still ``unknown`` (ADR 0005). Returns how many changed.

        The one way a stored event changes: only from ``unknown``, so a cause once found is never
        replaced, and a second refinement of the same event is a no-op. The new detail is appended
        to any detail the event had, which is kept.
        """
        if not ids:
            return 0
        marks = ", ".join("?" * len(ids))
        with write(self._conn) as conn:
            cursor = conn.execute(
                f"UPDATE events SET attribution = ?, detail = COALESCE(detail || '; ', '') || ? "
                f"WHERE attribution = 'unknown' AND id IN ({marks})",
                [attribution, detail, *ids],
            )
            return cursor.rowcount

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
        overrides: Mapping[str, tuple[str, str | None]] | None = None,
    ) -> int:
        """Write ``changes`` as events and replace ``source``'s state, in one transaction.

        Pass ``changes=[]`` to record a baseline without emitting events (first run for a source).
        ``overrides`` maps a key to its own ``(attribution, detail)`` when one pass mixes causes.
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
                overrides=overrides or {},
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

    def write_facts(self, facts: Facts, file_state: dict[str, Any] | None = None) -> int:
        """Upsert ``facts`` and, in the same transaction, the file's ``transcript_files`` row.

        One transaction, so a crash can never advance a file's offset past facts that were not
        written. Returns the rows inserted or changed (a re-read of identical facts is 0).
        Collisions between copies accumulate in ``self.tally``.
        """
        changed = 0
        with write(self._conn) as conn:
            for table, rows, columns in (
                ("requests", facts.requests, _REQUEST_COLUMNS),
                ("tool_calls", facts.tool_calls, _TOOL_CALL_COLUMNS),
                ("tool_results", facts.tool_results, _RESULT_COLUMNS),
                ("marks", facts.marks, _MARK_COLUMNS),
                ("request_configs", facts.request_configs, _CONFIG_COLUMNS),
            ):
                for row in rows:
                    for column in _REQUIRED[table]:
                        if row.get(column) is None:
                            raise KeyError(f"{table} fact lacks {column}")
                    before = conn.execute(_COLLISION_PROBES[table], (row[_KEYS[table]],)).fetchone()
                    written = max(conn.execute(_UPSERTS[table], _values(row, columns)).rowcount, 0)
                    handed_over = (
                        written
                        and before is not None
                        and table in _TIED_TABLES
                        and before["session_id"] != row["session_id"]
                    )
                    if handed_over and before["ts"] == row["ts"]:
                        # A tie handed to the smaller id: provisional, `resolve_ties` may hand it
                        # back. Counted there, and only if the owner really changed.
                        pass
                    else:
                        changed += written
                        if handed_over:
                            self._counted_moves.add((table, row[_KEYS[table]]))
                    if before is not None:
                        _tally(table, before, row, self.tally)
                        if table in _TIED_TABLES:
                            _remember_tie(conn, table, columns, before, row)
                            if written and before["session_id"] != row["session_id"]:
                                self._owner_before.setdefault(
                                    (table, row[_KEYS[table]]), before["session_id"]
                                )
            for row in facts.sessions:
                # Running totals (cost-state) are rewritten many times per read; what counts is
                # whether the row ends up different from before the ingest (see `resolve_ties`).
                stored = conn.execute(
                    "SELECT * FROM sessions WHERE session_id = ?", (row["session_id"],)
                ).fetchone()
                self._sessions_before.setdefault(
                    row["session_id"], None if stored is None else tuple(stored)
                )
                conn.execute(_SESSION_UPSERT, _values(row, _SESSION_COLUMNS))
            if file_state is not None:
                conn.execute(
                    _FILE_UPSERT,
                    (*_values(file_state, _FILE_COLUMNS), utc_iso(datetime.now(UTC))),
                )
        return changed

    def transcript_files(self) -> dict[str, dict[str, Any]]:
        """Every tracked transcript file, by path."""
        rows = self._conn.execute("SELECT * FROM transcript_files").fetchall()
        return {row["path"]: dict(row) for row in rows}

    def mark_files_missing(self, paths: Sequence[str]) -> None:
        """Note that these files are gone; their facts are kept (the database outlives cleanup)."""
        if not paths:
            return
        now = utc_iso(datetime.now(UTC))
        with write(self._conn) as conn:
            conn.executemany(
                "UPDATE transcript_files SET missing_since = ? "
                "WHERE path = ? AND missing_since IS NULL",
                [(now, path) for path in paths],
            )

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
            for statement in _V1:
                self._conn.execute(statement)  # idempotent; also makes `meta` readable
            found = self.schema_version()
            self._check_version(found)
            for version, statements in enumerate(_MIGRATIONS, start=1):
                if version > found:
                    for statement in statements:
                        self._conn.execute(statement)
                    if version == 3:
                        self._seed_run()
            if found != SCHEMA_VERSION:
                self._conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('schema_version', ?) "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                    (str(SCHEMA_VERSION),),
                )

    def _seed_run(self) -> None:
        """One reconstructed run from the earliest flag state to the newest sign of life.

        Only when the database already has flag state and no runs: a database that never ran the
        collector has nothing to reconstruct. Stamps with no zone are read as UTC.
        """
        if self._conn.execute("SELECT 1 FROM collector_runs LIMIT 1").fetchone():
            return
        stamps = [
            row[0]
            for row in self._conn.execute("SELECT updated_at FROM state WHERE source = 'flags'")
        ]
        if not stamps:
            return
        started = min(_aware(datetime.fromisoformat(stamp)) for stamp in stamps)
        alive = max([started, *self._liveness_evidence()])
        self._conn.execute(
            "INSERT INTO collector_runs (started_at, alive_at, startup_flag_events, reconstructed)"
            " VALUES (?, ?, NULL, 1)",
            (utc_iso(started), utc_iso(alive)),
        )

    def _liveness_evidence(self) -> list[datetime]:
        """Times at which the old collector demonstrably wrote something: state stamps, the
        ``seen.*`` markers, fetch times it recorded, and the newest event."""
        found: list[datetime] = []
        queries = (
            "SELECT updated_at FROM state",
            "SELECT value FROM meta WHERE key LIKE 'seen.%'",
            "SELECT MAX(ts) FROM events",
        )
        for query in queries:
            for (text,) in self._conn.execute(query):
                try:
                    found.append(_aware(datetime.fromisoformat(text)))
                except (TypeError, ValueError):
                    continue
        for (text,) in self._conn.execute("SELECT value FROM meta WHERE key LIKE 'fetched_ms.%'"):
            try:
                found.append(datetime.fromtimestamp(int(text) / 1000, tz=UTC))
            except (TypeError, ValueError, OverflowError, OSError):
                continue
        return found

    def rows(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        """A read query, for the report layer."""
        return self._conn.execute(sql, params).fetchall()

    def start_run(self) -> int:
        """Record that a collector started; returns the run id for ``heartbeat``."""
        now = utc_iso(datetime.now(UTC))
        with write(self._conn) as conn:
            cursor = conn.execute(
                "INSERT INTO collector_runs (started_at, alive_at) VALUES (?, ?)", (now, now)
            )
        return int(cursor.lastrowid)

    def heartbeat(self, run_id: int) -> None:
        with write(self._conn) as conn:
            conn.execute(
                "UPDATE collector_runs SET alive_at = ? WHERE id = ?",
                (utc_iso(datetime.now(UTC)), run_id),
            )

    def set_startup_flag_events(self, run_id: int, count: int) -> None:
        with write(self._conn) as conn:
            conn.execute(
                "UPDATE collector_runs SET startup_flag_events = ? WHERE id = ?", (count, run_id)
            )

    def count_flag_events_after(self, event_id: int) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM events WHERE source = 'flags' AND id > ?", (event_id,)
        ).fetchone()
        return int(row[0])

    def writer_inputs(self) -> WriterInputs:
        """The flag log, sessions and requests in the shape :func:`assign_writers` takes.

        Passes are the events grouped by ``ts``. The baseline is the flags state with every event
        undone. ``baseline_ts`` is empty when no flags state was ever stored.
        """
        from .flagstate import state_at  # flagstate imports Event from here

        # One deferred transaction is one WAL read snapshot: a pass committed by ``cgw watch``
        # between two of these reads would otherwise be in the state but not in the events, and
        # be folded into the baseline.
        self._conn.execute("BEGIN")
        try:
            inputs = self._writer_inputs(state_at)
        finally:
            self._conn.execute("ROLLBACK")  # read-only: nothing to commit
        return inputs

    def _writer_inputs(self, state_at: Any) -> WriterInputs:
        row = self._conn.execute(
            "SELECT MIN(updated_at) AS ts FROM state WHERE source = 'flags'"
        ).fetchone()
        if row["ts"] is None:
            return WriterInputs("", {}, [], [], [])
        baseline_ts = row["ts"]
        events = self.query_events(source="flags")
        by_ts: dict[str, list[Event]] = {}
        for event in events:
            by_ts.setdefault(event.ts, []).append(event)
        passes = []
        for ts, group in by_ts.items():
            group = sorted(group, key=lambda e: e.id)
            clients = next(
                (c for c in (parse_clients(e.detail) for e in group) if c is not None), None
            )
            passes.append(
                FlagPass(
                    ts,
                    group[-1].id,
                    [Change(e.key, e.old, e.new, "changed") for e in group],
                    clients,
                )
            )
        # The replay and ``state_at`` run in id order; a clock stepped back (NTP after a
        # suspend) makes ts disagree with it, so the watermark decides.
        passes.sort(key=lambda p: p.watermark)

        # ``seen.flags`` carries no time, so the earliest evidence of a first look is the state's
        # own ``updated_at``, then the earliest collector run. If neither is strictly before the
        # first pass (the cache was empty when first seen), the baseline row is left out.
        baseline_row = True
        if passes:
            first = min(datetime.fromisoformat(p.ts) for p in passes)
            if datetime.fromisoformat(baseline_ts) >= first:
                baseline_row = False
                run = self._conn.execute(
                    "SELECT MIN(started_at) AS ts FROM collector_runs"
                ).fetchone()
                if run["ts"] is not None and datetime.fromisoformat(run["ts"]) < first:
                    baseline_ts, baseline_row = run["ts"], True

        kinds = {
            r["session_id"]: ENTRYPOINT_KINDS[r["entrypoint"]]
            for r in self._conn.execute("SELECT session_id, entrypoint FROM sessions")
            if r["entrypoint"] in ENTRYPOINT_KINDS
        }
        # A session starts at its earliest request or mark; its version is its first request's.
        first_request = {
            r["session_id"]: r["cc_version"]
            for r in self._conn.execute(
                "SELECT session_id, cc_version, MIN(ts) FROM requests GROUP BY session_id"
            )
        }
        starts = self._conn.execute(
            "SELECT session_id, MIN(ts) AS ts FROM "
            "(SELECT session_id, ts FROM requests UNION ALL SELECT session_id, ts FROM marks) "
            "GROUP BY session_id"
        )
        sessions = [
            SessionStart(kinds[r["session_id"]], datetime.fromisoformat(r["ts"]), version)
            for r in starts
            if r["session_id"] in kinds and (version := first_request.get(r["session_id"]))
        ]
        since = utc_iso(datetime.fromisoformat(baseline_ts) - RECENT_PROFILE)
        activity = [
            Activity(kinds[r["session_id"]], datetime.fromisoformat(r["ts"]), r["cc_version"])
            for r in self._conn.execute(
                "SELECT session_id, ts, cc_version FROM requests "
                "WHERE cc_version IS NOT NULL AND ts >= ? ORDER BY ts",
                (since,),
            )
            if r["session_id"] in kinds
        ]
        baseline = state_at(self.load_state("flags"), events)
        return WriterInputs(baseline_ts, baseline, passes, sessions, activity, baseline_row)

    def replace_writers(self, writers: Sequence[Writer]) -> WriterStats:
        """Replace both derived tables with ``writers`` in one transaction."""
        stats = WriterStats()
        with write(self._conn) as conn:
            conn.execute("DELETE FROM flag_writers")
            conn.execute("DELETE FROM client_flag_changes")
            rows, change_rows = [], []
            for w in writers:
                stats.passes += 1
                if w.status == "assigned":
                    stats.cli += w.kind == "cli"
                    stats.desktop += w.kind == "desktop"
                    stats.headless += w.kind == "headless"
                elif w.status == "ambiguous_kind":
                    stats.ambiguous_kind += 1
                elif w.status == "ambiguous_version":
                    stats.ambiguous_version += 1
                rows.append(
                    (w.ts, w.watermark, w.status, w.kind, w.version, w.how, w.votes,
                     w.prev_ts, w.state_ts, None if w.changes is None else len(w.changes))
                )  # fmt: skip
                for c in w.changes or ():
                    stats.flaps += c.status == "flap"
                    change_rows.append(
                        (w.ts, w.kind, w.version, w.prev_ts, c.key, _encode(c.old),
                         _encode(c.new), c.status)
                    )  # fmt: skip
            conn.executemany(
                "INSERT INTO flag_writers (ts, watermark, status, kind, version, how, votes, "
                "prev_ts, state_ts, changes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.executemany(
                "INSERT INTO client_flag_changes (ts, kind, version, prev_ts, key, "
                "old_json, new_json, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                change_rows,
            )
        return stats

    def rebuild_writers(self) -> WriterStats:
        """Recompute who wrote every flag pass from the log, replacing the derived tables."""
        inputs = self.writer_inputs()
        if not inputs.baseline_ts:
            return self.replace_writers([])
        return self.replace_writers(
            assign_writers(
                inputs.baseline_ts,
                inputs.baseline,
                inputs.passes,
                sessions=inputs.sessions,
                activity=inputs.activity,
                baseline_row=inputs.baseline_row,
            )
        )

    def resolve_ties(self) -> int:
        """Give every tied copy to the session whose earliest record is earliest.

        Run after an ingest, once all copies are in, so the result does not depend on the order
        they arrived. A session's start is the earliest ts over what it owns and what it tied for;
        equal starts go to the smaller session id. Returns the rows moved.
        """
        moved = 0
        with write(self._conn) as conn:
            for table, key in _KEYS.items():
                if table not in _TIED_TABLES:
                    continue
                # A strictly earlier copy displaced the tie: those alternatives no longer apply.
                conn.execute(
                    "DELETE FROM tie_alternatives WHERE tbl = ? AND NOT EXISTS ("
                    f"SELECT 1 FROM {table} t WHERE t.{key} = tie_alternatives.key"
                    " AND t.ts = tie_alternatives.ts)",
                    (table,),
                )
            alternatives = conn.execute(
                "SELECT tbl, key, session_id, row_json FROM tie_alternatives"
            ).fetchall()
            sessions = sorted({row["session_id"] for row in alternatives})
            start: dict[str, str] = {}
            for i in range(0, len(sessions), 400):
                chunk = sessions[i : i + 400]
                marks = ", ".join("?" * len(chunk))
                union = " UNION ALL ".join(
                    f"SELECT session_id, ts FROM {t}" for t in (*_TIED_TABLES, "tie_alternatives")
                )
                for row in conn.execute(
                    f"SELECT session_id, MIN(ts) AS ts FROM ({union}) "
                    f"WHERE session_id IN ({marks}) GROUP BY session_id",
                    chunk,
                ):
                    start[row["session_id"]] = row["ts"]
            groups: dict[tuple[str, str], dict[str, str]] = {}
            for row in alternatives:
                groups.setdefault((row["tbl"], row["key"]), {})[row["session_id"]] = row["row_json"]
            for (table, key), copies in sorted(groups.items()):
                if len(copies) < 2:
                    continue
                winner = min(copies, key=lambda s: (start[s], s))
                columns = _TIED_TABLES[table]
                owner = conn.execute(
                    f"SELECT session_id FROM {table} WHERE {_KEYS[table]} = ?", (key,)
                ).fetchone()
                if owner is None or owner["session_id"] == winner:
                    continue
                self._owner_before.setdefault((table, key), owner["session_id"])
                copy = json.loads(copies[winner])
                updates = ", ".join(f"{c} = ?" for c in columns if c != _KEYS[table])
                conn.execute(
                    f"UPDATE {table} SET {updates} WHERE {_KEYS[table]} = ?",
                    [copy[c] for c in columns if c != _KEYS[table]] + [key],
                )
                moved += 1
            # Net moves: a row handed to another session by the upsert rule and handed back here
            # is not a move, and one that changed hands twice is one.
            net = sum(
                1
                for (table, key), first in self._owner_before.items()
                if conn.execute(
                    f"SELECT session_id FROM {table} WHERE {_KEYS[table]} = ?", (key,)
                ).fetchone()["session_id"]
                != first
            )
            self.uncounted_moves = sum(
                1
                for (table, key), first in self._owner_before.items()
                if (table, key) not in self._counted_moves
                and conn.execute(
                    f"SELECT session_id FROM {table} WHERE {_KEYS[table]} = ?", (key,)
                ).fetchone()["session_id"]
                != first
            )
            self.uncounted_moves += sum(
                1
                for session_id, before in self._sessions_before.items()
                if (
                    tuple(row)
                    if (
                        row := conn.execute(
                            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
                        ).fetchone()
                    )
                    else None
                )
                != before
            )
            self._sessions_before.clear()
            self._owner_before.clear()
            self._counted_moves.clear()
        self.tally.moved += net
        return net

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
        overrides: Mapping[str, tuple[str, str | None]],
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
                    *overrides.get(change.key, (attribution, detail)),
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


_TIED_TABLES = {
    "requests": _REQUEST_COLUMNS,
    "tool_calls": _TOOL_CALL_COLUMNS,
    "marks": _MARK_COLUMNS,
    "request_configs": _CONFIG_COLUMNS,
}
_KEYS = {
    "requests": "message_id",
    "tool_calls": "tool_use_id",
    "marks": "uuid",
    "tool_results": "tool_use_id",
    "request_configs": "request_ref",
}
_COLLISION_PROBES = {
    "requests": "SELECT * FROM requests WHERE message_id = ?",
    "tool_calls": "SELECT * FROM tool_calls WHERE tool_use_id = ?",
    "marks": "SELECT * FROM marks WHERE uuid = ?",
    "tool_results": "SELECT ts, is_error FROM tool_results WHERE tool_use_id = ?",
    "request_configs": "SELECT * FROM request_configs WHERE request_ref = ?",
}


def _remember_tie(
    conn: sqlite3.Connection,
    table: str,
    columns: Sequence[str],
    stored: sqlite3.Row,
    incoming: dict[str, Any],
) -> None:
    """Keep both copies when two sessions hold the same key at the same ts."""
    if stored["session_id"] == incoming["session_id"] or stored["ts"] != incoming["ts"]:
        return
    key = incoming[_KEYS[table]]
    for copy in (
        {c: stored[c] for c in columns},
        dict(zip(columns, _values(incoming, columns), strict=True)),
    ):
        conn.execute(
            "INSERT OR IGNORE INTO tie_alternatives (tbl, key, session_id, ts, row_json)"
            " VALUES (?, ?, ?, ?, ?)",
            (table, key, copy["session_id"], copy["ts"], json.dumps(copy)),
        )


def _tally(table: str, stored: sqlite3.Row, row: dict, tally: WriteTally) -> None:
    if table == "tool_results":
        # No session id here: a tie is the same ts with a different outcome.
        tally.ties += stored["ts"] == row["ts"] and stored["is_error"] != row.get("is_error")
        return
    if stored["session_id"] == row["session_id"]:
        return
    tally.ties += stored["ts"] == row["ts"]


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _values(row: dict[str, Any], columns: Sequence[str]) -> list[Any]:
    return [row.get(column) for column in columns]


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
