"""Finding the /model and /effort commands near a settings write, cheaply.

The transcript tree is about 1.1 GB, so this must never read all of it: only files whose mtime is
near the change, and only their tail.
"""

import json
import os
from datetime import UTC, datetime, timedelta

from claude_growthbook_watcher.transcripts import recent_command_events

WHEN = datetime(2026, 12, 9, 15, 0, 10, tzinfo=UTC)


def write_transcript(home, project: str, name: str, lines: list[str], mtime: datetime) -> None:
    path = home / ".claude" / "projects" / project / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    stamp = mtime.timestamp()
    os.utime(path, (stamp, stamp))


def command_line(ts: str, command: str = "/model") -> str:
    return json.dumps(
        {
            "type": "user",
            "timestamp": ts,
            "sessionId": "s1",
            "message": {"content": f"<command-name>{command}</command-name>"},
        }
    )


def test_finds_a_command_in_a_recently_touched_transcript(tmp_path):
    write_transcript(
        tmp_path, "-home-user-p", "sess", [command_line("2026-12-09T15:00:09.954Z")], WHEN
    )
    (found,) = recent_command_events(WHEN, home=tmp_path)
    assert found.command == "/model"


def test_skips_transcripts_untouched_since_long_before_the_change(tmp_path):
    old = WHEN - timedelta(days=3)
    write_transcript(
        tmp_path, "-home-user-p", "old", [command_line("2026-12-09T15:00:09.954Z")], old
    )
    assert recent_command_events(WHEN, home=tmp_path) == []


def padding(count: int, ts: str = "2026-12-09T14:00:00.000Z") -> list[str]:
    """Filler entries, timestamped well before the match window by default."""
    return [json.dumps({"type": "assistant", "timestamp": ts, "text": "x" * 500})] * count


def test_a_command_beyond_the_first_chunk_is_still_found(tmp_path):
    """Measured against the real tree, genuine /model entries do get buried deeper than 64 KiB."""
    lines = [command_line("2026-12-09T15:00:09.954Z")] + padding(400, "2026-12-09T15:00:10.000Z")
    write_transcript(tmp_path, "-home-user-p", "big", lines, WHEN)
    found = recent_command_events(WHEN, home=tmp_path, tail_bytes=4096)
    assert [event.command for event in found] == ["/model"]


def test_the_read_stops_once_the_window_is_covered(tmp_path):
    """It must not walk back through a 100 MB transcript to find nothing."""
    lines = [command_line("2026-12-09T09:00:00.000Z")] + padding(400)
    write_transcript(tmp_path, "-home-user-p", "big", lines, WHEN)
    # The first chunk already reaches back past the window, so the 06:00 command is never read.
    assert recent_command_events(WHEN, home=tmp_path, tail_bytes=4096) == []


def test_the_backwards_read_is_capped(tmp_path):
    lines = [command_line("2026-12-09T15:00:09.954Z")] + padding(400, "2026-12-09T15:00:10.000Z")
    write_transcript(tmp_path, "-home-user-p", "big", lines, WHEN)
    found = recent_command_events(WHEN, home=tmp_path, tail_bytes=1024, max_tail_bytes=4096)
    assert found == []


def test_a_cut_exactly_on_a_newline_keeps_the_whole_line(tmp_path):
    command = command_line("2026-12-09T15:00:09.954Z")
    lines = padding(3, "2026-12-09T15:00:00.000Z") + [command]
    write_transcript(tmp_path, "-home-user-p", "edge", lines, WHEN)
    path = tmp_path / ".claude" / "projects" / "-home-user-p" / "edge.jsonl"
    # Cut precisely at the newline before the command: the command line is complete, so dropping
    # a "partial" first line unconditionally would lose it.
    exact = len(command) + 1
    found = recent_command_events(WHEN, home=tmp_path, tail_bytes=exact, max_tail_bytes=exact)
    assert path.read_bytes()[-exact - 1 : -exact] == b"\n"
    assert [event.command for event in found] == ["/model"]


def test_searches_every_project_directory(tmp_path):
    write_transcript(
        tmp_path, "-home-user-a", "s", [command_line("2026-12-09T15:00:09.000Z")], WHEN
    )
    write_transcript(
        tmp_path, "-home-user-b", "s", [command_line("2026-12-09T15:00:11.000Z", "/effort")], WHEN
    )
    found = {event.command for event in recent_command_events(WHEN, home=tmp_path)}
    assert found == {"/model", "/effort"}


def test_no_transcript_tree_is_not_an_error(tmp_path):
    assert recent_command_events(WHEN, home=tmp_path) == []


def test_an_unreadable_transcript_is_skipped(tmp_path):
    write_transcript(tmp_path, "-home-user-p", "ok", [command_line("2026-12-09T15:00:09.9Z")], WHEN)
    bad = tmp_path / ".claude" / "projects" / "-home-user-p" / "bad.jsonl"
    bad.write_bytes(b"\x80\x81 not utf-8")
    os.utime(bad, (WHEN.timestamp(), WHEN.timestamp()))
    assert len(recent_command_events(WHEN, home=tmp_path)) == 1
