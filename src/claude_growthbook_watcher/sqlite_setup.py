"""SQLite connections that don't fail with "database is locked".

Vendored from the Organon, `concepts/sqlite-connection-setup/python_sqlite3.py` (status: tested,
updated 2026-11-27), trimmed to what this project uses. Required by `claude-config`
`rules/python.md`: WAL, foreign keys and busy_timeout on every connection.

The reader matters here: `cgw report` must never queue behind, or block, a `cgw watch` commit.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

BUSY_TIMEOUT_MS = 5000


def connect_writer(path: str | Path, busy_timeout_ms: int = BUSY_TIMEOUT_MS) -> sqlite3.Connection:
    """WAL, foreign keys, busy timeout, synchronous=NORMAL; issue BEGIN yourself (use `write`)."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, isolation_level=None, timeout=busy_timeout_ms / 1000)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
    con.execute("PRAGMA synchronous=NORMAL")  # safe in WAL; a power cut loses the last commits
    return con


def connect_reader(path: str | Path, busy_timeout_ms: int = BUSY_TIMEOUT_MS) -> sqlite3.Connection:
    """Read-only connection to an existing database (`mode=ro` never creates the file)."""
    uri = f"file:{quote(str(Path(path).resolve()))}?mode=ro"
    con = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=busy_timeout_ms / 1000)
    con.execute("PRAGMA query_only=ON")
    con.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
    return con


@contextmanager
def write(con: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """`BEGIN IMMEDIATE` ... `COMMIT`; any exception rolls everything back, DDL included."""
    con.execute("BEGIN IMMEDIATE")
    try:
        yield con
    except BaseException:
        con.execute("ROLLBACK")
        raise
    con.execute("COMMIT")
