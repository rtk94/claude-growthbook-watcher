"""One timestamp format everywhere: aware UTC, microseconds, ``+00:00``.

``datetime.isoformat()`` drops the fraction when it is exactly zero and transcripts write ``Z``,
so the three forms do not sort as strings. Everything stored goes through here.
"""

from datetime import UTC, datetime


def utc_iso(moment: datetime) -> str:
    """``2026-12-10T10:00:00.123000+00:00``: string order is time order."""
    return moment.astimezone(UTC).isoformat(timespec="microseconds")
