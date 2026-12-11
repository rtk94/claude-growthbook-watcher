"""Replace a file so a reader sees the old contents or the new, never half.

Vendored from the Organon `crash-safe-files` entry (`atomic_write.py`), adapted for a disposable
cache: no fsync of the file or the directory (a power cut may lose the newest line, which the next
call rewrites), no permission carry-over, and the temp name uses ``os.urandom`` so the module
imports nothing beyond ``os`` and ``re``.
"""

import os
import re
from pathlib import Path

_TMP_RE = re.compile(r"^\..+\.tmp\.(\d+)\.[0-9a-f]+$")


def atomic_write(path: Path, text: str) -> None:
    """Write ``.<name>.tmp.<pid>.<hex>`` beside ``path``, then rename it over ``path``.

    Each caller has its own temp file, so concurrent writers never share one; the last rename wins.
    """
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{os.urandom(4).hex()}")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):  # OverflowError: no pid can be that large
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    return True


def sweep_stale_tmp(directory: Path) -> int:
    """Delete temp files whose writer is gone (e.g. killed by a caller's ``timeout``).

    A live writer's temp is left alone. Returns how many were removed.
    """
    removed = 0
    try:
        entries = list(os.scandir(directory))
    except FileNotFoundError:
        return 0
    for entry in entries:
        m = _TMP_RE.match(entry.name)
        if not m or not entry.is_file(follow_symlinks=False) or _pid_alive(int(m.group(1))):
            continue
        try:
            os.unlink(entry.path)
            removed += 1
        except FileNotFoundError:
            pass
    return removed
