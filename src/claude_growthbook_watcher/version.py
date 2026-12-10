"""Which Claude Code is running, without spawning it.

``claude --version`` would be authoritative but costs a process launch on every event, and the
binary is ~300 MB. The native install points ``~/.local/bin/claude`` at
``~/.local/share/claude/versions/<version>``, so one readlink answers it.
"""

import re
from pathlib import Path
from typing import Any

_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")

_LAUNCHERS = (
    Path(".local") / "bin" / "claude",
    Path(".claude") / "local" / "claude",
)

#: Set when Claude Code last showed its entrance for a version. It records what was *seen*, so it
#: can lag an update by a session; only used when the symlink says nothing.
_CONFIG_KEY = "lastClawdEntranceVersion"


def claude_code_version(
    home: Path | None = None, flags_doc: dict[str, Any] | None = None
) -> str | None:
    """The installed version, or ``None`` if it cannot be determined cheaply."""
    base = Path.home() if home is None else home
    for launcher in _LAUNCHERS:
        candidate = _version_from_symlink(base / launcher)
        if candidate:
            return candidate
    cached = (flags_doc or {}).get(_CONFIG_KEY)
    return cached if isinstance(cached, str) and _VERSION_RE.match(cached) else None


def _version_from_symlink(launcher: Path) -> str | None:
    if not launcher.is_symlink():
        return None
    name = Path(launcher.readlink()).name
    return name if _VERSION_RE.match(name) else None
