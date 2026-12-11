"""Refining an ``unknown`` settings change once its cause can be seen (ADR 0005, layer 2).

A settings change made while a session was starting is usually a Claude Code startup prompt the
user accepted. That cannot be seen when the change is recorded: Claude Code creates the session's
transcript at its first prompt, and writes the earlier startup records into it then. So the
change is stored as ``unknown`` and refined once the transcript appears, for a limited time.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from .attribute import Attribution

#: How far after a change a session's first prompt may come and still explain it.
START_WINDOW = timedelta(minutes=5)

#: How long before a change a Claude Code process may have started and still be the session that
#: showed the prompt. The observed case: 80 s.
LAUNCH_WINDOW = timedelta(minutes=10)

#: How long an ``unknown`` change stays open to refinement. Past ``START_WINDOW``, plus time for
#: the transcript to be written and seen.
REFINE_FOR = START_WINDOW + timedelta(seconds=30)


@dataclass(frozen=True)
class SessionOpening:
    session_id: str
    #: The session's earliest record. Before the change only when something (a SessionStart hook,
    #: a slash command) was recorded before the first prompt.
    first_record: datetime
    first_prompt: datetime


def latest_launch(
    when: datetime, starts: Iterable[datetime], window: timedelta = LAUNCH_WINDOW
) -> datetime | None:
    """The latest Claude Code process start in the ``window`` before ``when``."""
    before = [start for start in starts if timedelta(0) < when - start <= window]
    return max(before, default=None)


def match_session_start(
    when: datetime,
    openings: Iterable[SessionOpening],
    *,
    launched: datetime | None,
    window: timedelta = START_WINDOW,
) -> Attribution | None:
    """A change made between a Claude Code launch and a session's first prompt.

    Both are required. A process started before the change (``launched``, from
    :func:`latest_launch`) rules out the common innocent shape, editing a setting and then
    launching ``claude``. A first prompt soon after the change says which session it was. Still
    an inference, and the detail says so.
    """
    if launched is None or launched >= when:
        return None
    near = [o for o in openings if timedelta(0) < o.first_prompt - when <= window]
    if not near:
        return None
    best = min(near, key=lambda o: o.first_prompt - when)
    before = (when - launched).total_seconds()
    after = (best.first_prompt - when).total_seconds()
    return Attribution(
        kind="session_start",
        detail=(
            f"inferred: a Claude Code process started {before:.0f}s before the change, and session "
            f"{best.session_id} showed its first prompt {after:.0f}s after it; likely a startup "
            "prompt"
        ),
    )
