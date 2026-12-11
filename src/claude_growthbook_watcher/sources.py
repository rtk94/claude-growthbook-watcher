"""Reading the sources. Read-only, always: Claude Code owns these files and rewrites them live."""

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .extract import FLAGS, PROMPTS, SETTINGS, extract_flags, extract_settings
from .prompts import extract_prompts


class SourceUnavailable(Exception):
    """The file is missing, or still unreadable after retrying.

    The caller must skip this source for this round and leave the stored state alone. Treating an
    unreadable file as empty would diff to thousands of "removed" events.
    """


@dataclass(frozen=True)
class Source:
    name: str
    path: Path
    extract: Callable[[dict[str, Any]], dict[str, Any]]

    @property
    def watch_dir(self) -> Path:
        """The directory to watch: Claude Code replaces these files by rename, so the events
        arrive on the parent directory, not the file."""
        return self.path.parent


def resolve_sources(home: Path | None = None) -> list[Source]:
    """The three sources, with ``~/.claude/settings.json``'s symlink resolved to its real path."""
    base = Path.home() if home is None else home
    settings = base / ".claude" / "settings.json"
    return [
        Source(name=FLAGS, path=base / ".claude.json", extract=extract_flags),
        # The same file again, for the markers of Claude Code's prompts (ADR 0005). Before
        # settings, so an answer written in the same burst is stored when the settings change is
        # attributed.
        Source(name=PROMPTS, path=base / ".claude.json", extract=extract_prompts),
        # resolve() follows a symlink (e.g. into a dotfiles repo) to the real file, which is
        # where writes land and so where inotify must watch. strict=False: it may not exist yet.
        Source(name=SETTINGS, path=settings.resolve(), extract=extract_settings),
    ]


def read_json(
    path: Path,
    *,
    attempts: int = 3,
    delay: float = 0.05,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Parse ``path`` as a JSON object, retrying a partial read.

    A read can land between Claude Code's write and its rename, so a decode error is usually
    transient. A missing file, or one still broken after ``attempts``, raises
    :class:`SourceUnavailable`.
    """
    last: Exception | None = None
    for attempt in range(attempts):
        try:
            with path.open("rb") as handle:  # never "r+" or "a": read-only toward every source
                doc = json.load(handle)
        except FileNotFoundError as exc:
            raise SourceUnavailable(f"{path} does not exist") from exc
        except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
            last = exc
            if attempt < attempts - 1:
                sleep(delay)
            continue
        if not isinstance(doc, dict):
            raise SourceUnavailable(f"{path} holds {type(doc).__name__}, expected an object")
        return doc
    raise SourceUnavailable(f"{path} unreadable after {attempts} attempts: {last}")
