"""Pure extraction: source JSON in, a flat ``{"key.sub": value}`` dict of tracked keys out.

Flattening rules, learned from the real files. See
``docs/adr/0002-flattening-and-tracked-keys.md``:

* Only non-empty objects recurse. ``{}`` and ``[]`` are values in their own right, because a
  flag going to or from empty is a real change.
* ``false`` and ``null`` are values, not absences. 1,427 of the 1,750 live flags are booleans and
  18 are ``null``; dropping them would hide most of what we are here to watch.
* A non-empty array is one leaf, not one leaf per index. Every array-valued flag observed so far is
  a membership list (model lists, server denylists), so per-index keys would turn one insertion
  into a cascade of spurious changes.
* A literal ``.`` in a flag or setting name is escaped, so a flag named ``a.b`` cannot collide
  with the nested path ``a`` → ``b``. No live key contains a dot, but their names are Anthropic's
  to choose, and a silent collision would drop one of the two values.
"""

import re
from typing import Any

from .diff import diff_states

FLAGS = "flags"
SETTINGS = "settings"
PROMPTS = "prompts"

#: ``unpin<Model>LaunchEffort`` keys in ``~/.claude.json`` pin a model's launch-time effort.
_UNPIN_RE = re.compile(r"^unpin.*LaunchEffort$")

#: Top-level settings keys that decide which model runs and how hard it thinks.
#: ``switchModelsOnFlag`` is here because it governs whether a server flag may change the model.
_SETTINGS_KEYS = ("model", "effortLevel", "autoCompactWindow", "switchModelsOnFlag")

#: Per-model pins: ``modelSettings.<model>.{effortLevel,autoCompactWindow,...}``.
_SETTINGS_SUBTREES = ("modelSettings",)

#: Environment overrides worth tracking. Deliberately narrow: output-size knobs such as
#: ``MAX_MCP_OUTPUT_TOKENS`` are not effort settings, so "TOKEN" is not a match term.
_ENV_RE = re.compile(r"MODEL|EFFORT|THINK|BUDGET|REASON")


class MalformedSource(ValueError):
    """A tracked container is present but is not an object.

    Raised rather than silently treated as empty: an empty flag cache diffs to ~2,095 "removed"
    events and overwrites the stored state, so a truncated or half-written read must abort the
    whole extraction instead of being mistaken for "Anthropic withdrew every flag".
    """


def escape(name: str) -> str:
    """Escape one key segment so dots inside a name cannot be read as path separators."""
    return name.replace("\\", "\\\\").replace(".", "\\.")


def flatten(value: Any, prefix: str) -> dict[str, Any]:
    """Flatten ``value`` into dotted keys under ``prefix``.

    ``prefix`` is used as given; callers escape the segments they append (see :func:`escape`).
    """
    if isinstance(value, dict) and value:
        flat: dict[str, Any] = {}
        for name, child in value.items():
            flat.update(flatten(child, f"{prefix}.{escape(str(name))}"))
        return flat
    return {prefix: value}


def extract_flags(doc: dict[str, Any]) -> dict[str, Any]:
    """Extract tracked keys from a parsed ``~/.claude.json``.

    The fetch time is not a tracked key: it moves on every fetch, so diffing it would emit an
    event whenever Claude Code talked to the server. It rides along on events instead, via
    :func:`fetched_at_ms`.

    Raises :class:`MalformedSource` if a tracked container is present but not an object.
    """
    features = _require_dict(doc, "cachedGrowthBookFeatures")
    mirror = _require_dict(doc, "cachedFeatureFlags")
    flat: dict[str, Any] = {}
    for name, value in features.items():
        flat.update(flatten(value, f"{FLAGS}.{escape(name)}"))
    for name, value in _require_dict(doc, "cachedExperimentData").items():
        flat.update(flatten(value, f"experiment.{escape(name)}"))
    for key, value in doc.items():
        if _UNPIN_RE.match(key):
            flat.update(flatten(value, f"unpin.{escape(key)}"))
    # ``cachedFeatureFlags`` duplicates ``cachedGrowthBookFeatures`` exactly as of 2026-12-09.
    # Track the duplicate as one synthetic boolean so we notice if the two ever part ways, without
    # storing 1,750 keys twice. Compared through diff_states, not ``!=``, so that this key obeys
    # the same rules as every other: type-strict, and blind to array order.
    flat["meta.mirror_diverged"] = bool(diff_states(_flat_cache(mirror), _flat_cache(features)))
    return flat


def fetched_at_ms(doc: dict[str, Any]) -> int | None:
    """Return ``cachedGrowthBookFeaturesAt`` in epoch **milliseconds**, or ``None`` if absent."""
    value = doc.get("cachedGrowthBookFeaturesAt")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def extract_settings(doc: dict[str, Any]) -> dict[str, Any]:
    """Extract tracked model/effort keys from a parsed ``settings.json``."""
    flat: dict[str, Any] = {}
    for key in _SETTINGS_KEYS:
        if key in doc:
            flat.update(flatten(doc[key], escape(key)))
    for key in _SETTINGS_SUBTREES:
        if key in doc:
            flat.update(flatten(_require_dict(doc, key), escape(key)))
    for name, value in _require_dict(doc, "env").items():
        if _ENV_RE.search(name):
            flat.update(flatten(value, f"env.{escape(name)}"))
    return flat


def _flat_cache(cache: dict[str, Any]) -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for name, value in cache.items():
        flat.update(flatten(value, escape(name)))
    return flat


def _require_dict(doc: dict[str, Any], key: str) -> dict[str, Any]:
    value = doc.get(key)
    if value is None and key not in doc:
        return {}
    if not isinstance(value, dict):
        raise MalformedSource(f"{key} is {type(value).__name__}, expected an object")
    return value
