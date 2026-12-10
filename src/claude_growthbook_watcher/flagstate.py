"""Pure flag-state reconstruction and collector coverage (ADR 0003 section 4).

``state_at`` undoes events; ``coverage`` says whether the collector was watching at a moment. The
SQL views in ``store.py`` compute the same coverage in SQL, so a change to the rules here must be
made there too (``tests/test_flag_views.py`` pins both to the same cases).
"""

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from .diff import MISSING
from .store import Event

#: The latest run is trusted this long after its last heartbeat: the interval is 60 s. Runs that
#: have a later run are trusted only up to their own ``alive_at``.
GRACE = timedelta(seconds=120)


def state_at(current: dict[str, Any], events_after: Iterable[Event]) -> dict[str, Any]:
    """The flag state before ``events_after`` happened: undo them newest first.

    ``old`` absent means the key did not exist, so it is deleted; anything else (``None``,
    ``False``, ``0``, ``[]`` included) is restored as it was. Returns a new dict.
    """
    state = dict(current)
    for event in sorted(events_after, key=lambda e: e.id, reverse=True):
        if event.old is MISSING:
            state.pop(event.key, None)
        else:
            state[event.key] = event.old
    return state


def coverage(ts: str, runs: Sequence[Mapping[str, Any]]) -> str:
    """``before_log``, ``observed``, ``gap_quiet``, ``gap_changed`` or ``down`` at ``ts``.

    A gap is quiet only when the next run's startup pass recorded zero flag events; an unknown
    count (``None``) is not evidence of quiet.
    """
    moment = datetime.fromisoformat(ts)
    ordered = sorted(runs, key=lambda r: datetime.fromisoformat(r["started_at"]))
    if not ordered or moment < datetime.fromisoformat(ordered[0]["started_at"]):
        return "before_log"
    last_start = datetime.fromisoformat(ordered[-1]["started_at"])
    for run in ordered:
        start = datetime.fromisoformat(run["started_at"])
        end = datetime.fromisoformat(run["alive_at"])
        if start >= last_start:  # nothing later: its next heartbeat may just be late
            end += GRACE
        if start <= moment <= end:
            return "observed"
    for run in ordered:
        if datetime.fromisoformat(run["started_at"]) > moment:
            return "gap_quiet" if run["startup_flag_events"] == 0 else "gap_changed"
    return "down"
