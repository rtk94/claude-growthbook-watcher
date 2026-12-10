"""Rendering the event log as a timeline.

Times are stored as UTC and shown in local time: the question a report answers is "what changed
while I was working", and that is a local-clock question.
"""

import re
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta

from .diff import MISSING
from .store import Event

_RELATIVE_RE = re.compile(r"^(\d+)([smhd])$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}


def parse_since(text: str, *, now: datetime | None = None) -> str:
    """Turn ``30m``, ``7d``, ``2026-12-09`` or a full timestamp into a UTC ISO string.

    A bare date means local midnight, because that is the day the reader means.
    """
    now = datetime.now(UTC) if now is None else now
    relative = _RELATIVE_RE.match(text)
    if relative:
        amount, unit = int(relative.group(1)), relative.group(2)
        return (now - timedelta(**{_UNITS[unit]: amount})).astimezone(UTC).isoformat()
    if _DATE_RE.match(text):
        midnight = datetime.fromisoformat(text).astimezone()  # local midnight
        return midnight.astimezone(UTC).isoformat()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(
            f"cannot read {text!r} as a time; use 30m, 24h, 7d, 2026-12-09, or a full timestamp"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.astimezone(UTC).isoformat()


def render(events: Sequence[Event], *, verbose: bool = False) -> list[str]:
    """A timeline, oldest first, grouped by local day."""
    if not events:
        return ["no changes recorded"]
    ordered = sorted(events, key=lambda event: (event.ts, event.id))
    lines: list[str] = []
    day = None
    for event in ordered:
        stamp = _local(event.ts)
        # A row whose timestamp cannot be parsed still gets reported: one bad value must not
        # take the whole timeline down with it.
        heading = stamp.strftime("%Y-%m-%d (%A)") if stamp else "unknown date"
        if heading != day:
            day = heading
            if lines:
                lines.append("")
            lines.append(heading)
        clock = f"{stamp:%H:%M:%S}" if stamp else f"{event.ts!r:>8}"
        lines.append(
            f"  {clock}  {event.source:8}  {event.key}: "
            f"{_show(event.old)} -> {_show(event.new)}  [{event.attribution}]"
        )
        if verbose:
            for note in _notes(event):
                lines.append(f"            {note}")
    lines.append("")
    lines.append(_summary(ordered))
    return lines


def _summary(events: Sequence[Event]) -> str:
    keys = {event.key for event in events}
    kinds = sorted({event.attribution for event in events})
    return (
        f"{_count(len(events), 'change')}, {_count(len(keys), 'key')}, "
        f"attributed to: {', '.join(kinds)}"
    )


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _notes(event: Event) -> Iterable[str]:
    if event.detail:
        yield event.detail
    if event.cc_version:
        yield f"claude {event.cc_version}"
    if event.fetched_at:
        fetched = _local(event.fetched_at)
        yield (
            f"flags fetched {fetched:%Y-%m-%d %H:%M:%S}"
            if fetched
            else (f"flags fetched at an unreadable time ({event.fetched_at!r})")
        )


def _local(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value or "").astimezone()
    except ValueError:
        return None


def _show(value: object) -> str:
    return "absent" if value is MISSING else repr(value)
