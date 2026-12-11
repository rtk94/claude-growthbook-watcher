"""`cgw-statusline`: the `cgw status --line` segment, cached for a status bar.

A status bar redraws often, and `cgw` takes ~0.1 s to start, mostly importing its own modules.
This command imports only the stdlib at module level, so a cache hit costs a bare interpreter
start (~20 ms); the database code is imported only to refresh a stale line. It always prints one
line and exits 0: a status bar must never go blank or show a traceback.
"""

import os
import sys
import time
import zlib
from pathlib import Path

from .paths import default_db_path

MAX_AGE = 30.0  # seconds a cached line is shown before it is recomputed
BUSY_TIMEOUT_MS = 500  # a refresh must not stall the redraw behind a locked database
_ERROR = "cgw ✗ error"

USAGE = """\
usage: cgw-statusline

Print one segment for a status line, such as Claude Code's statusLine command: whether the cgw
collector is running and what it has caught lately (the same text as `cgw status --line`),
cached for 30 s under $XDG_CACHE_HOME. NO_COLOR turns colour off. Always exits 0.
"""


def cache_path(*, color: bool) -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    # Keyed by database and colour, so a `CGW_DB=... cgw-statusline` run never shows, or leaves
    # behind, another database's line, and NO_COLOR callers never get escapes. crc32: a name, not
    # a secret, and zlib is built in (hashlib costs startup time).
    db = os.path.abspath(default_db_path())
    tag = f"{zlib.crc32(db.encode()):08x}"
    name = f"statusline.{tag}" if color else f"statusline.{tag}.nocolor"
    return Path(base) / "claude-growthbook-watcher" / name


def fresh_line(path: Path, now: float, max_age: float) -> str | None:
    """The cached line if it is younger than ``max_age``; None if missing, stale, future-dated
    (clock skew) or empty."""
    try:
        age = now - os.stat(path).st_mtime
        if not 0 <= age < max_age:
            return None
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return text or None


def compute_line(color: bool) -> str:
    from datetime import UTC, datetime

    from .status import Unavailable, fail_line, read_status, render_line

    now = datetime.now(UTC)
    found = read_status(default_db_path(), now, busy_timeout_ms=BUSY_TIMEOUT_MS)
    if isinstance(found, Unavailable):
        return fail_line(found.short, color=color)
    return render_line(found, now, color=color)


def _store(path: Path, line: str) -> None:
    from .atomic import atomic_write, sweep_stale_tmp

    path.parent.mkdir(parents=True, exist_ok=True)
    sweep_stale_tmp(path.parent)
    atomic_write(path, line + "\n")


def _print(line: str) -> None:
    try:
        print(line, flush=True)
    except BrokenPipeError:
        # Nobody is reading (the caller's timeout fired). Point stdout at /dev/null so the
        # interpreter's final flush cannot print a traceback either.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] in ("-h", "--help"):
        print(USAGE, end="")
        return 0
    color = not os.environ.get("NO_COLOR")
    path = cache_path(color=color)
    line = fresh_line(path, time.time(), MAX_AGE)
    if line is None:
        try:
            line = compute_line(color)
        except Exception:  # anything at all: a status bar gets a line, never a traceback
            line = f"\x1b[31m{_ERROR}\x1b[0m" if color else _ERROR
        _print(line)  # before caching: nothing that goes wrong there may cost the line
        from contextlib import suppress

        with suppress(Exception):  # a cache that cannot be written only costs speed
            _store(path, line)
        return 0
    _print(line)
    return 0
