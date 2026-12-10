"""One timestamp format everywhere: aware UTC, microseconds, ``+00:00``."""

from datetime import UTC, datetime, timedelta, timezone

from claude_growthbook_watcher.times import utc_iso


def test_renders_microseconds_and_numeric_offset():
    assert utc_iso(datetime(2026, 12, 10, 10, 0, 0, 123000, tzinfo=UTC)) == (
        "2026-12-10T10:00:00.123000+00:00"
    )


def test_zero_microseconds_are_still_written():
    # The event log's isoformat() drops them, which breaks string ordering against these.
    assert (
        utc_iso(datetime(2026, 12, 10, 10, 0, 0, tzinfo=UTC)) == "2026-12-10T10:00:00.000000+00:00"
    )


def test_converts_other_zones_to_utc():
    plus_two = timezone(timedelta(hours=2))
    assert utc_iso(datetime(2026, 12, 10, 12, 0, 0, tzinfo=plus_two)) == (
        "2026-12-10T10:00:00.000000+00:00"
    )


def test_string_order_is_time_order():
    a = utc_iso(datetime(2026, 12, 10, 10, 0, 0, tzinfo=UTC))
    b = utc_iso(datetime(2026, 12, 10, 10, 0, 0, 1, tzinfo=UTC))
    c = utc_iso(datetime(2026, 12, 10, 10, 0, 1, tzinfo=UTC))
    assert a < b < c
