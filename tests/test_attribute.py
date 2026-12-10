"""Attribution: who most likely caused this change."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from claude_growthbook_watcher.attribute import (
    Attribution,
    attribute_flag_change,
    attribute_settings_change,
    audit_available,
    match_command,
    parse_command_entries,
)

WHEN = datetime(2026, 12, 9, 15, 0, 10, tzinfo=UTC)


def entry(ts: str, command: str = "/model") -> str:
    """One transcript line, shaped like the real ones."""
    return json.dumps(
        {
            "type": "user",
            "timestamp": ts,
            "sessionId": "s1",
            "cwd": "/home/user/p",
            "version": "2.1.341",
            "message": {
                "role": "user",
                "content": (
                    f"<command-name>{command}</command-name>\n"
                    "<command-message>x</command-message>\n<command-args></command-args>"
                ),
            },
        }
    )


class TestFlagAttribution:
    def test_a_newer_fetch_time_means_the_server_pushed_it(self):
        result = attribute_flag_change(1796876718321, 1796880000000)
        assert result.kind == "server"
        assert "fetch" in (result.detail or "")

    def test_an_unchanged_fetch_time_is_not_attributed_to_the_server(self):
        assert attribute_flag_change(1796876718321, 1796876718321).kind == "unknown"

    def test_a_first_ever_fetch_time_counts_as_server(self):
        assert attribute_flag_change(None, 1796880000000).kind == "server"

    def test_a_fetch_time_going_backwards_is_not_server(self):
        # A restored backup or a clock change, not a push.
        assert attribute_flag_change(1796880000000, 1796876718321).kind == "unknown"

    def test_a_missing_new_fetch_time_is_unknown(self):
        assert attribute_flag_change(1796876718321, None).kind == "unknown"


class TestParseCommandEntries:
    def test_finds_a_model_command(self):
        (found,) = parse_command_entries([entry("2026-12-09T15:00:09.954Z")])
        assert found.command == "/model"
        assert found.ts == datetime(2026, 12, 9, 15, 0, 9, 954000, tzinfo=UTC)
        assert found.session_id == "s1"

    def test_finds_an_effort_command(self):
        (found,) = parse_command_entries([entry("2026-12-09T15:00:09.954Z", "/effort")])
        assert found.command == "/effort"

    def test_ignores_other_commands(self):
        assert parse_command_entries([entry("2026-12-09T15:00:09.954Z", "/clear")]) == []

    def test_ignores_assistant_text_that_merely_mentions_the_command(self):
        line = '{"type": "assistant", "timestamp": "2026-12-09T15:00:09.954Z",'
        line += ' "message": {"content": "run <command-name>/model</command-name>"}}'
        assert parse_command_entries([line]) == []

    def test_survives_a_truncated_last_line(self):
        # Reading a transcript tail starts mid-line, and the file may be appended to as we read.
        lines = ['{"type": "user", "timestamp": "2026-1', entry("2026-12-09T15:00:09.954Z")]
        assert len(parse_command_entries(lines)) == 1

    def test_survives_an_entry_with_no_timestamp(self):
        assert parse_command_entries(['{"type": "user", "message": {"content": "/model"}}']) == []


class TestMatchCommand:
    @pytest.fixture
    def events(self):
        return parse_command_entries(
            [
                entry("2026-12-09T15:00:09.954Z", "/model"),
                entry("2026-12-09T15:30:00.000Z", "/effort"),
            ]
        )

    def test_a_command_just_before_the_change_matches(self, events):
        result = match_command(events, WHEN, window=timedelta(seconds=10))
        assert result is not None
        assert result.kind == "command"
        assert "/model" in (result.detail or "")

    def test_a_command_outside_the_window_does_not_match(self, events):
        # The nearest command is 46 ms before WHEN, so the window has to be tighter than that.
        assert match_command(events, WHEN, window=timedelta(milliseconds=10)) is None

    def test_a_command_far_from_the_change_does_not_match(self, events):
        when = datetime(2026, 12, 9, 18, 0, 0, tzinfo=UTC)
        assert match_command(events, when, window=timedelta(seconds=15)) is None

    def test_the_nearest_command_wins(self, events):
        when = datetime(2026, 12, 9, 15, 29, 59, tzinfo=UTC)
        result = match_command(events, when, window=timedelta(seconds=10))
        assert "/effort" in (result.detail or "")

    def test_a_command_after_the_change_also_matches(self, events):
        # The write can land before the transcript entry is flushed.
        when = datetime(2026, 12, 9, 15, 0, 5, tzinfo=UTC)
        assert match_command(events, when, window=timedelta(seconds=10)) is not None

    def test_no_events_means_no_match(self):
        assert match_command([], WHEN, window=timedelta(seconds=10)) is None


class TestAuditAvailability:
    def test_absent_ausearch_means_unavailable(self):
        assert audit_available(which=lambda _name: None) is False

    def test_present_ausearch_means_available(self):
        assert audit_available(which=lambda _name: "/usr/sbin/ausearch") is True


class TestSettingsAttribution:
    def test_falls_back_to_a_transcript_command(self):
        events = parse_command_entries([entry("2026-12-09T15:00:09.954Z")])
        result = attribute_settings_change(WHEN, commands=events, audit=False)
        assert result.kind == "command"

    def test_unknown_when_nothing_explains_it(self):
        result = attribute_settings_change(WHEN, commands=[], audit=False)
        assert result == Attribution(kind="unknown", detail=None)

    def test_audit_is_reported_as_unimplemented_rather_than_silently_skipped(self):
        # auditd is not installed on this machine, so the record parsing is deliberately absent.
        # If audit ever becomes available, the attribution must say it was not consulted.
        result = attribute_settings_change(WHEN, commands=[], audit=True)
        assert result.kind == "unknown"
        assert "audit" in (result.detail or "")
