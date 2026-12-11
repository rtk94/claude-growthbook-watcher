"""Finding `/model` and `/effort` commands in session transcripts, cheaply.

The transcript tree is about 1.1 GB, so a settings change must not trigger a full scan. Only
transcripts whose mtime is near the change are opened, and only their last few kilobytes are read.
"""

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

from .attribute import DEFAULT_WINDOW, CommandEvent, parse_command_entries
from .records import facts_from_record
from .refine import SessionOpening

log = logging.getLogger(__name__)

#: How much of each candidate transcript to read first, from the end.
DEFAULT_TAIL_BYTES = 64 * 1024

#: Cap on the backwards read. A fixed 64 KiB tail is not enough: measured against the real
#: transcript tree, several genuine /model entries had more than that appended within the match
#: window, so the command fell outside the tail and attribution silently degraded to "unknown".
#: The read grows until it covers the window, so the usual case still reads only 64 KiB.
MAX_TAIL_BYTES = 4 * 1024 * 1024

#: Added to the search window when deciding which files are worth opening. A transcript's mtime
#: moves on every append, so a file touched a little after the change can still hold the command.
DEFAULT_MARGIN = timedelta(minutes=5)


def recent_command_events(
    when: datetime,
    *,
    home: Path | None = None,
    window: timedelta = DEFAULT_WINDOW,
    margin: timedelta = DEFAULT_MARGIN,
    tail_bytes: int = DEFAULT_TAIL_BYTES,
    max_tail_bytes: int = MAX_TAIL_BYTES,
) -> list[CommandEvent]:
    """Commands found in transcripts touched around ``when``."""
    base = Path.home() if home is None else home
    root = base / ".claude" / "projects"
    if not root.is_dir():
        return []
    span = window + margin
    events: list[CommandEvent] = []
    for path in root.glob("*/*.jsonl"):
        try:
            touched = datetime.fromtimestamp(path.stat().st_mtime, tz=when.tzinfo)
        except OSError:  # removed between glob and stat
            continue
        if abs(touched - when) > span:
            continue
        events.extend(_commands_in(path, when, window, tail_bytes, max_tail_bytes))
    return events


def _commands_in(
    path: Path,
    when: datetime,
    window: timedelta,
    tail_bytes: int,
    max_tail_bytes: int,
) -> list[CommandEvent]:
    """Read backwards from the end of ``path`` until the match window is covered."""
    try:
        size = path.stat().st_size
    except OSError:
        return []
    want = max(1, min(tail_bytes, max_tail_bytes))
    horizon = when - window
    while True:
        lines = _tail_lines(path, want, size)
        earliest = _earliest_ts(lines)
        covered = earliest is not None and earliest <= horizon
        if covered or want >= size or want >= max_tail_bytes:
            return parse_command_entries(lines)
        want = min(want * 2, max_tail_bytes)


def _tail_lines(path: Path, tail_bytes: int, size: int) -> list[str]:
    """The last ``tail_bytes`` of ``path`` as lines, without a partial leading line."""
    offset = max(0, size - tail_bytes)
    try:
        with path.open("rb") as handle:
            if offset:
                # Start one byte early: if that byte is the newline, the next line is whole and
                # must not be thrown away.
                handle.seek(offset - 1)
                blob = handle.read(tail_bytes + 1)
                if blob.startswith(b"\n"):
                    blob = blob[1:]
                else:
                    _, _, blob = blob.partition(b"\n")
            else:
                blob = handle.read()
    except OSError as exc:
        log.debug("skipping transcript %s: %s", path, exc)
        return []
    return blob.decode("utf-8", errors="replace").splitlines()


def _earliest_ts(lines: list[str]) -> datetime | None:
    """The timestamp of the first entry that has one; transcripts are append-ordered."""
    for line in lines:
        if '"timestamp"' not in line:
            continue
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(entry, dict):
            continue
        value = entry.get("timestamp")
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(value)
            except ValueError:
                continue
    return None


#: How much of a transcript to read looking for its first prompt. A session's first prompt comes
#: within its first few records; a file without one this far in is not a session starting.
OPENING_MAX_BYTES = 1024 * 1024

_USER_ACTIONS = ("prompt", "command")

_MTIME_SLACK = timedelta(seconds=1)


def session_openings(
    since: datetime, *, home: Path | None = None, max_bytes: int = OPENING_MAX_BYTES
) -> list[SessionOpening]:
    """The first record and first prompt of each session transcript written to since ``since``.

    Read from the start, stopping at the first prompt. Only top-level transcripts: a subagent's
    file is not a session the user started.
    """
    base = Path.home() if home is None else home
    root = base / ".claude" / "projects"
    if not root.is_dir():
        return []
    openings = []
    for path in root.glob("*/*.jsonl"):
        try:
            touched = datetime.fromtimestamp(path.stat().st_mtime, tz=since.tzinfo)
        except OSError:  # removed between glob and stat
            continue
        # File times come from the kernel's coarse clock and can read a few ms early.
        if touched < since - _MTIME_SLACK:
            continue
        opening = _opening(path, max_bytes)
        if opening is not None:
            openings.append(opening)
    return openings


def _opening(path: Path, max_bytes: int) -> SessionOpening | None:
    first: datetime | None = None
    read = 0
    try:
        with path.open("rb") as handle:
            for raw in handle:
                read += len(raw)
                if read > max_bytes:
                    return None
                try:
                    record = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if not isinstance(record, dict):
                    continue
                ts = _parse(record.get("timestamp"))
                if ts is None:
                    continue
                first = first or ts
                marks = facts_from_record(record).marks
                if any(mark["kind"] in _USER_ACTIONS for mark in marks):
                    return SessionOpening(path.stem, first_record=first, first_prompt=ts)
    except OSError as exc:
        log.debug("skipping transcript %s: %s", path, exc)
    return None


def _parse(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    # A time without a zone cannot be compared with the change's UTC time.
    return parsed if parsed.tzinfo is not None else None
