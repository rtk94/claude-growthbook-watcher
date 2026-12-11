"""Where the database lives. Stdlib only, so `cgw-statusline` can name its cache without loading
the store."""

import os
from pathlib import Path


def default_db_path() -> Path:
    """``$CGW_DB``, else ``$XDG_DATA_HOME``, else ``~/.local/share``."""
    override = os.environ.get("CGW_DB")
    if override:
        return Path(override)
    data_home = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(data_home) / "claude-growthbook-watcher" / "cgw.db"
