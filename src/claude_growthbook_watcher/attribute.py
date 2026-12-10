"""Attribution: the most likely cause of a change.

Flags are easy: Claude Code stamps `cachedGrowthBookFeaturesAt` when it fetches, so a change that
arrives with a newer fetch time came from the server.

Settings are harder, because the writer can be Rich, the Desktop app, a `/model` or `/effort`
command, or a migration, and nothing records which. Order of preference:

1. an auditd record for the write (pid, exe) — **not implemented**, see :func:`audit_available`;
2. a `/model` or `/effort` command in a session transcript near that time;
3. `unknown`.
"""

import json
import re
import shutil
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

#: How far from a settings write to look for a command that explains it.
DEFAULT_WINDOW = timedelta(seconds=15)

_COMMANDS = ("/model", "/effort")
_COMMAND_RE = re.compile(r"<command-name>(/[a-z-]+)</command-name>")


@dataclass(frozen=True)
class Attribution:
    kind: str
    detail: str | None = None


@dataclass(frozen=True)
class CommandEvent:
    command: str
    ts: datetime
    session_id: str | None
    cwd: str | None


def attribute_flag_change(old_fetched_ms: int | None, new_fetched_ms: int | None) -> Attribution:
    """`server` when the fetch time moved forward, else `unknown`.

    A fetch time that goes backwards means a restored backup or a clock change, not a push, so it
    is deliberately not attributed to the server.
    """
    if new_fetched_ms is None:
        return Attribution(kind="unknown", detail="no fetch time in the flag cache")
    if old_fetched_ms is None or new_fetched_ms > old_fetched_ms:
        return Attribution(kind="server", detail=f"fetch time advanced to {new_fetched_ms}")
    return Attribution(kind="unknown", detail="flag cache changed without a new fetch time")


def audit_available(which: Callable[[str], str | None] = shutil.which) -> bool:
    """Whether auditd's query tool is installed.

    True only means it could be consulted. The record parsing is deliberately not written: auditd
    is not installed on this machine, ADR 0001 leaves the unprivileged read path unsettled, and
    attribution logic that has never run against a real record would be worse than an honest gap.
    """
    return which("ausearch") is not None


def parse_command_entries(lines: Iterable[str]) -> list[CommandEvent]:
    """Pick `/model` and `/effort` entries out of transcript JSONL lines.

    Tolerates a truncated first or last line: a tail read starts mid-line, and the file may be
    appended to while being read.
    """
    events = []
    for line in lines:
        line = line.strip()
        if not line or not any(command in line for command in _COMMANDS):
            continue
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(entry, dict) or entry.get("type") != "user":
            continue
        ts = _parse_ts(entry.get("timestamp"))
        if ts is None:
            continue
        content = (entry.get("message") or {}).get("content")
        if not isinstance(content, str):
            continue
        match = _COMMAND_RE.search(content)
        if match is None or match.group(1) not in _COMMANDS:
            continue
        events.append(
            CommandEvent(
                command=match.group(1),
                ts=ts,
                session_id=entry.get("sessionId"),
                cwd=entry.get("cwd"),
            )
        )
    return events


def match_command(
    events: Sequence[CommandEvent], when: datetime, window: timedelta = DEFAULT_WINDOW
) -> Attribution | None:
    """The command nearest ``when`` within ``window``, in either direction.

    Either direction, because the settings write and the transcript append race each other.
    """
    near = [event for event in events if abs(event.ts - when) <= window]
    if not near:
        return None
    best = min(near, key=lambda event: abs(event.ts - when))
    offset = (best.ts - when).total_seconds()
    detail = f"{best.command} at {best.ts.isoformat()} ({offset:+.2f}s)"
    if best.session_id:
        detail += f" in session {best.session_id}"
    return Attribution(kind="command", detail=detail)


def attribute_settings_change(
    when: datetime,
    *,
    commands: Sequence[CommandEvent],
    audit: bool,
    window: timedelta = DEFAULT_WINDOW,
) -> Attribution:
    """Walk the preference order and return the first answer that holds."""
    matched = match_command(commands, when, window)
    if matched is not None:
        return matched
    if audit:
        return Attribution(
            kind="unknown", detail="auditd is available but record parsing is not implemented"
        )
    return Attribution(kind="unknown", detail=None)


def _parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None
