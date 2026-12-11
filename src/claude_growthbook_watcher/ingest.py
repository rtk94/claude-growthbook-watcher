"""Incremental, idempotent, read-only ingest of ``projects/**/*.jsonl`` into the v2 tables.

Transcripts are opened ``rb`` and never written. Per file we keep the byte offset just after the
last newline consumed; facts and the new offset are committed together in short transactions, so a
crash can lose time but never facts. See ADR 0003 section 5.
"""

import fcntl
import json
import logging
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from .records import Facts, facts_from_record
from .store import Store, WriterStats

log = logging.getLogger(__name__)

DEFAULT_CHUNK_ROWS = 2000

# A line is parsed only if it names a wanted type; json spacing varies, so match the bare quoted
# name. This may only skip lines that cannot be wanted records.
_WANTED = tuple(
    f'"{name}"'.encode()
    for name in ("assistant", "user", "system", "cost-state", "derived-from", "api-request")
)


class IngestAlreadyRunning(RuntimeError):
    """Another ingest holds ``<db>.ingest.lock``."""


class ProjectsDirNotFound(RuntimeError):
    """The projects directory does not exist or cannot be listed."""


@dataclass
class IngestStats:
    files_seen: int = 0
    files_opened: int = 0
    rows_written: int = 0
    skipped_records: int = 0
    ties: int = 0  # copies with the same key and ts but another session id
    moved: int = 0  # stored rows whose session id changed because another copy won
    writers: WriterStats = field(default_factory=WriterStats)
    writers_failed: bool = False  # the derived tables were left as they were


def run_ingest(
    projects_dir: Path | str,
    db_path: Path | str,
    *,
    full: bool = False,
    chunk_rows: int = DEFAULT_CHUNK_ROWS,
) -> IngestStats:
    """Ingest every changed transcript under ``projects_dir`` into the database at ``db_path``."""
    projects_dir, db_path = Path(projects_dir), Path(db_path)
    try:
        # Checked before anything is opened: a missing tree must not read as "every file deleted".
        with os.scandir(projects_dir):
            pass
    except OSError as exc:
        raise ProjectsDirNotFound(f"projects directory not found: {projects_dir}") from exc
    lock_path = Path(f"{db_path}.ingest.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise IngestAlreadyRunning(f"another ingest holds {lock_path}") from None
        with Store(db_path) as store:
            return _ingest(store, projects_dir, full=full, chunk_rows=max(1, chunk_rows))


def _walk(projects_dir: Path) -> Iterator[str]:
    for root, dirs, names in os.walk(projects_dir):
        dirs.sort()
        for name in sorted(names):
            if name.endswith(".jsonl"):
                yield os.path.join(root, name)


def _ingest(store: Store, projects_dir: Path, *, full: bool, chunk_rows: int) -> IngestStats:
    stats = IngestStats()
    ties0, moved0 = store.tally.ties, store.tally.moved
    known = store.transcript_files()
    seen: set[str] = set()
    for path in _walk(projects_dir):
        stats.files_seen += 1
        seen.add(path)
        try:
            st = os.stat(path)
        except OSError:
            seen.discard(path)
            continue
        prev = known.get(path)
        offset = 0
        if prev is not None and not full:
            same_file = prev["dev"] == st.st_dev and prev["inode"] == st.st_ino
            unchanged = (
                same_file
                and prev["size"] == st.st_size
                and prev["mtime_ns"] == st.st_mtime_ns
                and prev["missing_since"] is None
            )
            if unchanged:
                continue
            if same_file and st.st_size >= prev["offset"]:
                offset = prev[
                    "offset"
                ]  # else replaced or truncated: safe to re-read, it's idempotent
        _ingest_file(store, projects_dir, path, offset, chunk_rows, stats)
    store.mark_files_missing(
        [p for p, row in known.items() if p not in seen and not row["missing_since"]]
    )
    store.resolve_ties()
    try:
        stats.writers = store.rebuild_writers()
    except Exception:
        # The rebuild is one transaction, so the old derived tables are intact; the transcript
        # facts above are already committed and must not be lost to a derived-table bug.
        log.exception("rebuilding flag_writers failed; keeping the previous rows")
        stats.writers_failed = True
    stats.rows_written += store.uncounted_moves  # owner changes no write counted: net only
    stats.ties = store.tally.ties - ties0
    stats.moved = store.tally.moved - moved0
    return stats


def _own_session(projects_dir: Path, path: str) -> tuple[str | None, str | None]:
    """``(session id, project)`` of a top-level ``<project>/<session>.jsonl``, else Nones.

    Subagent and workflow files are named after an agent, not the session, so they set neither.
    """
    parts = Path(path).relative_to(projects_dir).parts
    if len(parts) == 2:
        return Path(parts[1]).stem, parts[0]
    return None, None


def _count(facts: Facts) -> int:
    return (
        len(facts.requests)
        + len(facts.tool_calls)
        + len(facts.tool_results)
        + len(facts.marks)
        + len(facts.sessions)
        + len(facts.request_configs)
    )


def _extend(into: Facts, more: Facts) -> None:
    into.requests += more.requests
    into.tool_calls += more.tool_calls
    into.tool_results += more.tool_results
    into.marks += more.marks
    into.sessions += more.sessions
    into.request_configs += more.request_configs


def _merge_sessions(rows: list[dict]) -> list[dict]:
    merged: dict[str, dict] = {}
    for row in rows:
        target = merged.setdefault(row["session_id"], {})
        for key, value in row.items():
            if value is not None and not (key == "entrypoint" and key in target):
                target[key] = value
    return list(merged.values())


def _ingest_file(
    store: Store,
    projects_dir: Path,
    path: str,
    offset: int,
    chunk_rows: int,
    stats: IngestStats,
) -> None:
    session_id, project = _own_session(projects_dir, path)
    # Room for the project row that rides along with every chunk that has facts.
    limit = max(1, chunk_rows - 1) if session_id else chunk_rows
    try:
        fh = open(path, "rb")  # noqa: SIM115  # read-only by construction: Claude Code's files
    except OSError:
        return  # vanished or unreadable between the walk and now; the next run decides
    with fh:
        stats.files_opened += 1
        opened = os.fstat(fh.fileno())
        fh.seek(offset)
        facts = Facts()
        position = offset

        def flush(upto: int, *, final: bool) -> None:
            nonlocal facts
            if session_id and project and _count(facts):
                facts.sessions.append({"session_id": session_id, "project": project})
            facts.sessions = _merge_sessions(facts.sessions)
            # Size and mtime are the opened file's, and only a finished file may claim them: an
            # interrupted run must look changed so the next one resumes from the stored offset.
            state = {
                "path": path,
                "dev": opened.st_dev,
                "inode": opened.st_ino,
                "size": opened.st_size if final else None,
                "mtime_ns": opened.st_mtime_ns if final else None,
                "offset": upto,
            }
            stats.rows_written += store.write_facts(facts, state)
            facts = Facts()

        pending = 0
        for line in fh:
            if not line.endswith(b"\n"):
                break  # still being written: leave it for the next run
            start, position = position, position + len(line)
            if not any(token in line for token in _WANTED):
                continue
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                stats.skipped_records += 1
                continue
            more = facts_from_record(record, file_session_id=session_id)
            stats.skipped_records += more.skipped
            size = _count(more)
            if pending and pending + size > limit:
                flush(start, final=False)
                pending = 0
            _extend(facts, more)
            pending += size
        flush(position, final=True)
