"""Pure diffing: two flat states in, a sorted list of :class:`Change` out."""

import json
from dataclasses import dataclass
from typing import Any, Literal

Kind = Literal["added", "removed", "changed"]


class _Missing:
    """Sentinel for "this key was not present", which is not the same as a ``null`` value."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "MISSING"

    def __bool__(self) -> bool:
        return False


#: Marks an absent key in :attr:`Change.old` or :attr:`Change.new`.
MISSING = _Missing()


@dataclass(frozen=True)
class Change:
    key: str
    old: Any
    new: Any
    kind: Kind


def diff_states(old: dict[str, Any], new: dict[str, Any]) -> list[Change]:
    """Return the changes from ``old`` to ``new``, ordered by key."""
    changes = []
    for key in sorted(old.keys() | new.keys()):
        before = old.get(key, MISSING)
        after = new.get(key, MISSING)
        if values_equal(before, after):
            continue
        if before is MISSING:
            kind: Kind = "added"
        elif after is MISSING:
            kind = "removed"
        else:
            kind = "changed"
        changes.append(Change(key=key, old=before, new=after, kind=kind))
    return changes


def values_equal(before: Any, after: Any) -> bool:
    """Compare two flat-state values.

    Types must match, so a flag turning from ``0`` into ``false`` is a change rather than being
    swallowed by Python's ``0 == False``. Arrays are compared as multisets: every array-valued flag
    seen so far is a membership list, and a reorder carries no information worth an event.
    """
    if before is MISSING or after is MISSING:
        return before is after
    if type(before) is not type(after):
        return False
    if isinstance(before, list):
        return _members(before) == _members(after)
    if isinstance(before, float):
        # Compare on the JSON form so NaN equals NaN. json.loads accepts a bare NaN, and a
        # self-unequal value would otherwise emit a "changed" event on every single write burst,
        # forever. Keeps scalars consistent with _members, which already stringifies.
        return json.dumps(before) == json.dumps(after)
    return bool(before == after)


def _members(value: list[Any]) -> list[str]:
    return sorted(json.dumps(item, sort_keys=True) for item in value)
