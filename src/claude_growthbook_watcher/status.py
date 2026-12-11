"""`cgw status`: is the collector alive, and what has it caught lately.

``gather`` is the only part that reads the database; the rest is pure. "Alive" is the latest
run's heartbeat within ``flagstate.GRACE``, the same rule the coverage views use, so the status
line and ``cgw sessions`` cannot disagree about whether the collector was watching.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta

from .flagstate import GRACE
from .store import Store
from .times import utc_iso

#: The schema that added `client_flag_changes` (ADR 0006).
PER_CLIENT_SCHEMA = 5

GREEN, RED, YELLOW, RESET = "\x1b[32m", "\x1b[31m", "\x1b[33m", "\x1b[0m"


@dataclass(frozen=True)
class Status:
    alive_at: datetime | None  # the latest run's heartbeat; None if no run was ever recorded
    # Per-client `server` changes (ADR 0006), one per key. None: the database predates them.
    # Rebuilt by `cgw ingest`, so these lag by up to the ingest interval.
    server_changes_24h: int | None
    last_server_change: datetime | None
    unknown_7d: int  # events whose cause stayed `unknown` after refinement


def gather(store: Store, now: datetime) -> Status:
    run = store.rows("SELECT alive_at FROM collector_runs ORDER BY id DESC LIMIT 1")
    unknown = store.rows(
        "SELECT count(*) AS n FROM events WHERE attribution = 'unknown' AND ts >= ?",
        (utc_iso(now - timedelta(days=7)),),
    )
    # By version, not by catching the query's error: a locked or damaged v5 database must be
    # reported as unreadable, not quietly shown without its figures.
    if store.schema_version() < PER_CLIENT_SCHEMA:
        count, last = None, None
    else:
        changes = store.rows(
            "SELECT count(*) FILTER (WHERE ts >= ?) AS n, max(ts) AS last"
            " FROM client_flag_changes WHERE status = 'server'",
            (utc_iso(now - timedelta(hours=24)),),
        )
        count, last = changes[0]["n"], changes[0]["last"]
    return Status(
        alive_at=datetime.fromisoformat(run[0]["alive_at"]) if run else None,
        server_changes_24h=count,
        last_server_change=datetime.fromisoformat(last) if last else None,
        unknown_7d=unknown[0]["n"],
    )


def is_active(status: Status, now: datetime) -> bool:
    return status.alive_at is not None and now - status.alive_at <= GRACE


def ago(delta: timedelta) -> str:
    """The largest whole unit: ``45s``, ``14m``, ``3h`` (up to 47h), then ``2d``."""
    seconds = max(0, int(delta.total_seconds()))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 48 * 3600:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def render_line(status: Status, now: datetime, *, color: bool) -> str:
    """One status-line segment: ``cgw ● 12Δ/24h · last 2h · 3?`` or ``cgw ✗ down 14m``."""

    def paint(code: str, text: str) -> str:
        return f"{code}{text}{RESET}" if color else text

    if status.alive_at is None:
        return paint(RED, "cgw ✗ never ran")
    if not is_active(status, now):
        return paint(RED, f"cgw ✗ down {ago(now - status.alive_at)}")
    parts = [f"cgw {paint(GREEN, '●')}"]
    if status.server_changes_24h is not None:
        parts[0] += f" {status.server_changes_24h}Δ/24h"
        last = status.last_server_change
        parts.append(f"last {ago(now - last) if last else 'none'}")
    if status.unknown_7d:
        parts.append(paint(YELLOW, f"{status.unknown_7d}?"))
    return " · ".join(parts)


def render(status: Status, now: datetime) -> Iterator[str]:
    """The same figures in words, for a person at a terminal."""
    if status.alive_at is None:
        yield "collector: never ran (no run recorded in this database)"
    elif is_active(status, now):
        yield f"collector: running (last heartbeat {ago(now - status.alive_at)} ago)"
    else:
        yield f"collector: not running (last heartbeat {ago(now - status.alive_at)} ago)"
    if status.server_changes_24h is None:
        yield "per-client flag changes: not in this database yet; run `cgw ingest`"
    else:
        yield (
            f"{status.server_changes_24h} flag changes from the server in the last 24 h"
            " (one per key, as of the last `cgw ingest`)"
        )
        last = status.last_server_change
        yield f"last server change: {ago(now - last) + ' ago' if last else 'none recorded'}"
    yield f"{status.unknown_7d} changes with unknown cause in the last 7 days"
