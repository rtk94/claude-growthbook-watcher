"""Claude Code's own prompts, seen through the markers it keeps in ``~/.claude.json`` (ADR 0005).

When the user accepts one of Claude Code's prompts, Claude Code changes ``settings.json`` and
writes nothing to the session transcript, so transcript matching cannot explain the change. It
does record who was asked and who answered, as lists of account ids in top-level keys. Each list
is tracked by its **length only**: the ids are never stored.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from typing import Any, Protocol

from .attribute import DEFAULT_WINDOW, Attribution

PREFIX = "prompt."

#: Detail of the marker events themselves; the key says which marker moved.
PROMPT_PASS_DETAIL = "Claude Code recorded one of its prompts being shown or answered"


@dataclass(frozen=True)
class Marker:
    key: str
    #: What the prompt offered, for the detail text.
    prompt: str
    #: Settings keys (globs over flattened keys) that answering it changes. Empty for markers
    #: kept as context only, such as "shown".
    explains: tuple[str, ...] = ()


#: Every marker cgw knows. A new prompt is added here when it has been observed, not guessed from
#: a naming pattern (ADR 0005).
MARKERS: tuple[Marker, ...] = (
    Marker("lowerAutoWindowTriedOn", "auto-compact window"),
    Marker("lowerAutoWindowAskedOf", "auto-compact window"),
    Marker("lowerAutoWindowToldTo", "auto-compact window"),
    Marker(
        "lowerAutoWindowAnsweredBy",
        "auto-compact window",
        explains=("autoCompactWindow", "modelSettings.*.autoCompactWindow"),
    ),
)


class StoredEvent(Protocol):
    ts: str
    key: str
    old: Any
    new: Any


def extract_prompts(doc: dict[str, Any]) -> dict[str, Any]:
    """The length of each known marker list in a parsed ``~/.claude.json``.

    An absent marker is not a key. A marker that is present but not a list is ``None``: its
    format changed, which is worth one event, but it must not stop the other markers from being
    tracked (raising would skip the whole source on every write from then on).
    """
    flat: dict[str, Any] = {}
    for marker in MARKERS:
        if marker.key not in doc:
            continue
        value = doc[marker.key]
        flat[PREFIX + marker.key] = len(value) if isinstance(value, list) else None
    return flat


def marker_for(setting_key: str) -> Marker | None:
    """The marker whose answer explains a change to ``setting_key``, if any."""
    for marker in MARKERS:
        if any(fnmatchcase(setting_key, pattern) for pattern in marker.explains):
            return marker
    return None


def match_prompt(
    setting_key: str,
    when: datetime,
    events: Iterable[StoredEvent],
    window: timedelta = DEFAULT_WINDOW,
) -> Attribution | None:
    """The answer nearest ``when`` that explains ``setting_key``, within ``window`` either side.

    Either side, because Claude Code writes ``~/.claude.json`` and ``settings.json`` separately
    and their order is not known. In the service the answer is in practice at or before ``when``:
    ``prompts`` is collected before ``settings``, so an answer stored later in a separate burst is
    only found when an ``unknown`` event is refined afterwards.
    """
    marker = marker_for(setting_key)
    if marker is None:
        return None
    candidates = []
    for event in events:
        if event.key != PREFIX + marker.key or not _grew(event.old, event.new):
            continue
        offset = (datetime.fromisoformat(event.ts) - when).total_seconds()
        if abs(offset) <= window.total_seconds():
            candidates.append((abs(offset), offset, event))
    if not candidates:
        return None
    _, offset, best = min(candidates, key=lambda c: c[0])
    change = f"{marker.key} {_count(best.old)} → {_count(best.new)}"
    return Attribution(
        kind="prompt",
        detail=f"accepted the {marker.prompt} prompt ({change} at {best.ts}, {offset:+.2f}s)",
    )


def _grew(old: Any, new: Any) -> bool:
    return _as_int(new) > _as_int(old)


def _as_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _count(value: Any) -> str:
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else "absent"
