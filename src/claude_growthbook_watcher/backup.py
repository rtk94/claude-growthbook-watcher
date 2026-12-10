"""Consistent, verified, gzipped backup of the live database, with rotation and an optional scrub.

Adapted from the Organon, `concepts/sqlite-online-backup/python.py` (status: tested, updated
2026-11-27). Changes from the original: owner-only mode by default (the file holds session ids and
project names), the integrity check also runs on the raw snapshot before anything touches it (a
`VACUUM` rebuilds indexes and would hide a bad one), `VACUUM` only after a scrub, a timestamped
name, rotation, and a scrub that removes identifying text.

A plain `cp` of a WAL database can be torn; the online backup API copies a consistent snapshot while
`cgw watch` and `cgw ingest` keep writing. The source is opened `mode=rw` on purpose: SQLite needs
the `-shm` file to read a WAL database, so the directory holding the database must stay writable
(the systemd unit therefore does not mark it read-only). We write no rows to the source, but this is
not a strictly read-only open: if ours is the last connection to close, SQLite may checkpoint the
WAL into the database file and delete the `-wal` and `-shm` files, which changes the file's bytes
and mtime (never its content). A read-only source file is opened read-only by SQLite instead.

A scrubbed copy is named `cgw-scrubbed-<stamp>.db.gz` and is rotated apart from real backups, so
making one can never push a real backup out of the newest N.
"""

import contextlib
import gzip
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

BACKUP_NAME = re.compile(r"cgw-\d{8}T\d{6}Z\.db\.gz")
SCRUBBED_NAME = re.compile(r"cgw-scrubbed-\d{8}T\d{6}Z\.db\.gz")
STALE_TEMP_AGE_S = 24 * 3600
_OWN_TEMP = re.compile(r"\.(backup|partial)-.*")
DEFAULT_KEEP = 7
BUSY_TIMEOUT_MS = 5000


class BackupError(RuntimeError):
    pass


@dataclass(frozen=True)
class BackupInfo:
    path: Path
    schema_version: int  # PRAGMA user_version
    db_bytes: int  # size of the uncompressed snapshot
    out_bytes: int  # size of what was written


def _remove_quietly(*paths: str | Path | None) -> None:
    for p in paths:
        if p is None:
            continue
        with contextlib.suppress(FileNotFoundError):
            os.remove(p)


def _fsync_dir(directory: Path) -> None:
    """Persist a rename on POSIX; a no-op where a directory cannot be opened."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def backup_name(now: datetime | None = None, *, scrubbed: bool = False) -> str:
    prefix = "cgw-scrubbed" if scrubbed else "cgw"
    return f"{prefix}-{(now or datetime.now(UTC)):%Y%m%dT%H%M%SZ}.db.gz"


def _remove_stale_temporaries(directory: Path) -> None:
    """Delete this tool's own leftovers from a crashed run, once they are a day old.

    A younger one may belong to a backup that is running right now.
    """
    cutoff = time.time() - STALE_TEMP_AGE_S
    for path in directory.iterdir():
        if _OWN_TEMP.fullmatch(path.name) and path.is_file():
            with contextlib.suppress(OSError):
                if path.stat().st_mtime < cutoff:
                    path.unlink()


def _integrity(con: sqlite3.Connection, what: str) -> None:
    check = con.execute("PRAGMA integrity_check").fetchone()[0]
    if check != "ok":
        raise BackupError(f"integrity check failed on the {what}: {check}")


def scrub_identifying_text(con: sqlite3.Connection) -> None:
    """Replace what names a project, a path or a cause with NULL or a numbered stand-in.

    Counts, ids, hashes, tokens, flag keys and values are kept: they are what the analysis needs.
    The stand-ins are ordinals, so they carry no part of the original.
    """
    con.execute("BEGIN")
    projects = [
        r[0]
        for r in con.execute(
            "SELECT DISTINCT project FROM sessions WHERE project IS NOT NULL ORDER BY project"
        )
    ]
    con.executemany(
        "UPDATE sessions SET project = ? WHERE project = ?",
        [(f"project-{i}", name) for i, name in enumerate(projects, start=1)],
    )
    paths = [r[0] for r in con.execute("SELECT path FROM transcript_files ORDER BY path")]
    con.executemany(
        "UPDATE transcript_files SET path = ? WHERE path = ?",
        [(f"transcript-{i}", path) for i, path in enumerate(paths, start=1)],
    )
    con.execute("UPDATE events SET detail = NULL")
    con.execute("COMMIT")


def backup_sqlite(
    db_path: str | os.PathLike,
    out_dir: str | os.PathLike,
    *,
    scrub: Callable[[sqlite3.Connection], object] | None = None,
    keep: int | None = None,
    mode: int = 0o600,
    now: datetime | None = None,
) -> BackupInfo:
    """Write ``cgw-<UTC stamp>.db.gz`` into ``out_dir`` and prune to the newest ``keep``.

    With ``scrub`` the file is ``cgw-scrubbed-<stamp>.db.gz`` and only scrubbed copies are pruned,
    and only when ``keep`` is given. Otherwise ``keep`` defaults to 7 and only real backups are
    pruned. Nothing is written, and nothing pruned, if any step fails.
    """
    db_path, out_dir = Path(db_path), Path(out_dir)
    if keep is not None and keep < 1:
        raise BackupError(f"keep must be at least 1, got {keep}")
    if not db_path.is_file():  # sqlite3.connect would silently create an empty database
        raise BackupError(f"no database at {db_path}")
    out_dir.mkdir(parents=True, exist_ok=True)
    _remove_stale_temporaries(out_dir)
    out_path = out_dir / backup_name(now, scrubbed=scrub is not None)
    fd, snap = tempfile.mkstemp(prefix=".backup-", suffix=".db", dir=out_dir)
    os.close(fd)
    partial: Path | None = None
    try:
        try:
            src = sqlite3.connect(f"file:{quote(str(db_path.resolve()))}?mode=rw", uri=True)
            try:
                src.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
                dst = sqlite3.connect(snap)
                try:
                    src.backup(dst)
                finally:
                    dst.close()
            finally:
                src.close()
            dst = sqlite3.connect(snap, isolation_level=None)
            try:
                dst.execute("PRAGMA journal_mode=DELETE")  # one self-contained file
                _integrity(dst, "snapshot")
                if scrub is not None:
                    dst.execute("PRAGMA secure_delete=ON")  # scrubbed rows leave no trace
                    scrub(dst)
                    dst.execute("VACUUM")
                    _integrity(dst, "scrubbed snapshot")
                version = dst.execute("PRAGMA user_version").fetchone()[0]
            finally:
                dst.close()
        except sqlite3.Error as exc:
            raise BackupError(f"cannot back up {db_path}: {exc}") from exc

        partial = out_dir / f".partial-{secrets.token_hex(6)}-{out_path.name}"
        # Created owner-only from the start, so the data is never readable under a lax umask.
        out_fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(out_fd, "wb") as out, open(snap, "rb") as snapshot:
            os.fchmod(out.fileno(), mode)
            with gzip.GzipFile(fileobj=out, mode="wb", mtime=0) as gz:  # mtime=0: reproducible
                shutil.copyfileobj(snapshot, gz)
            out.flush()
            os.fsync(out.fileno())  # data on disk before the rename can be
        os.replace(partial, out_path)
        partial = None
        _fsync_dir(out_dir)  # make the rename itself survive a power loss
        info = BackupInfo(out_path, version, os.path.getsize(snap), os.path.getsize(out_path))
    finally:
        _remove_quietly(snap, snap + "-journal", partial)
    if scrub is None:
        prune(out_dir, DEFAULT_KEEP if keep is None else keep, protect=info.path)
    elif keep is not None:
        prune(out_dir, keep, protect=info.path, scrubbed=True)
    return info


def prune(
    directory: Path, keep: int, *, protect: Path | None = None, scrubbed: bool = False
) -> list[Path]:
    """Delete all but the newest ``keep`` backups of one kind; other files are never touched.

    ``protect`` (the file just written) is always one of the kept, whatever its name sorts as: a
    future-dated file must not cost us the backup we just made.
    """
    pattern = SCRUBBED_NAME if scrubbed else BACKUP_NAME
    ours = sorted(p for p in directory.iterdir() if pattern.fullmatch(p.name) and p.is_file())
    others = [p for p in ours if p != protect]
    room = keep - (1 if protect in ours else 0)
    doomed = others[: len(others) - room] if room < len(others) else []
    for path in doomed:
        path.unlink()
    return doomed
