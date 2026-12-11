"""The report: a readable timeline of what changed, in local time."""

from datetime import UTC, datetime

import pytest

from claude_growthbook_watcher.diff import MISSING
from claude_growthbook_watcher.report import parse_since, render
from claude_growthbook_watcher.store import Event

NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)


def event(**kwargs) -> Event:
    base = dict(
        id=1,
        ts="2026-12-10T05:30:01+00:00",
        source="flags",
        key="flags.tengu_velvet_hammer",
        old=False,
        new=True,
        cc_version="2.1.341",
        fetched_at="2026-12-10T05:30:00+00:00",
        attribution="server",
        detail="fetch time advanced to 1796880601551",
    )
    return Event(**(base | kwargs))


class TestParseSince:
    @pytest.mark.parametrize(
        ("text", "expected_hours"),
        [("30m", 0.5), ("24h", 24), ("7d", 168), ("90s", 0.025)],
    )
    def test_relative_spans(self, text, expected_hours):
        cutoff = datetime.fromisoformat(parse_since(text, now=NOW))
        assert (NOW - cutoff).total_seconds() == pytest.approx(expected_hours * 3600)

    def test_a_bare_date_is_local_midnight_of_that_day(self):
        # A reader typing a date means their own day, not a UTC one.
        expected = datetime.fromisoformat("2026-12-09").astimezone().astimezone(UTC)
        assert parse_since("2026-12-09", now=NOW) == expected.isoformat()
        assert datetime.fromisoformat(parse_since("2026-12-09", now=NOW)).astimezone().hour == 0

    def test_a_full_timestamp_passes_through(self):
        assert parse_since("2026-12-09T15:00:00+00:00", now=NOW) == "2026-12-09T15:00:00+00:00"

    def test_the_result_is_utc_so_it_compares_with_stored_timestamps(self):
        assert parse_since("1d", now=NOW).endswith("+00:00")

    @pytest.mark.parametrize("text", ["", "soon", "7w", "-3h", "h", "3.5h"])
    def test_nonsense_is_rejected(self, text):
        with pytest.raises(ValueError):
            parse_since(text, now=NOW)


class TestRender:
    def test_no_events_says_so(self):
        assert "no changes" in "\n".join(render([])).lower()

    def test_a_change_shows_old_and_new(self):
        out = "\n".join(render([event()]))
        assert "flags.tengu_velvet_hammer" in out
        assert "False -> True" in out

    def test_times_are_shown_in_local_time(self):
        # Stored UTC 05:30:01; the reader thinks in local time.
        stamp = datetime.fromisoformat("2026-12-10T05:30:01+00:00").astimezone()
        assert stamp.strftime("%H:%M:%S") in "\n".join(render([event()]))

    def test_an_absent_value_reads_as_absent_not_as_a_sentinel(self):
        out = "\n".join(render([event(old=MISSING)]))
        assert "absent -> True" in out
        assert "MISSING" not in out

    def test_the_attribution_is_shown(self):
        assert "server" in "\n".join(render([event()]))

    def test_the_detail_is_only_shown_when_asked(self):
        assert "fetch time advanced" not in "\n".join(render([event()]))
        assert "fetch time advanced" in "\n".join(render([event()], verbose=True))

    def test_events_are_listed_oldest_first_so_it_reads_as_a_timeline(self):
        early = event(id=1, ts="2026-12-10T05:00:00+00:00", key="flags.early")
        late = event(id=2, ts="2026-12-10T06:00:00+00:00", key="flags.late")
        out = "\n".join(render([late, early]))  # the store hands them over newest first
        assert out.index("flags.early") < out.index("flags.late")

    def test_a_day_header_separates_days(self):
        day_one = event(id=1, ts="2026-12-08T12:00:00+00:00")
        day_two = event(id=2, ts="2026-12-09T12:00:00+00:00")
        lines = render([day_two, day_one])
        headers = [line for line in lines if line.startswith("2026-12-")]
        assert len(headers) == 2

    def test_the_summary_counts_events_and_keys(self):
        out = "\n".join(render([event(id=1), event(id=2, key="flags.other")]))
        assert "2 changes" in out
        assert "2 keys" in out

    def test_a_single_change_is_not_pluralised(self):
        out = "\n".join(render([event()]))
        assert "1 change, 1 key," in out

    def test_an_unreadable_timestamp_does_not_take_the_report_down(self):
        lines = render([event(id=1, ts=""), event(id=2, key="flags.fine")])
        out = "\n".join(lines)
        assert "unknown date" in out
        assert "flags.fine" in out  # the good row is still reported

    def test_an_unreadable_fetch_time_is_reported_as_such(self):
        out = "\n".join(render([event(fetched_at="not a time")], verbose=True))
        assert "unreadable time" in out

    def test_the_claude_code_version_is_shown_when_it_changes_meaning(self):
        assert "2.1.341" in "\n".join(render([event()], verbose=True))


def writer(**kwargs) -> dict:
    base = dict(
        ts="2026-12-10T05:30:01+00:00", watermark=1, status="assigned", kind="cli",
        version="2.1.341", how="nearest", votes="cli=12 desktop=0", changes=1,
    )  # fmt: skip
    return base | kwargs


def lines_with(events, writers, verbose=True):
    return render(events, verbose=verbose, writers=writers)


class TestWriters:
    def test_without_writers_the_output_is_byte_identical(self):
        events = [
            event(id=1),
            event(id=2, key="flags.b"),
            event(id=3, ts="2026-12-10T06:00:00+00:00"),
        ]
        for verbose in (False, True):
            plain = render(events, verbose=verbose)
            assert render(events, verbose=verbose, writers=None) == plain
            assert render(events, verbose=verbose, writers={}) == plain

    def test_without_v_the_writers_are_not_shown(self):
        events = [event()]
        w = {events[0].ts: writer()}
        assert render(events, writers=w) == render(events)

    def test_the_first_event_of_a_pass_is_annotated_once(self):
        events = [event(id=1), event(id=2, key="flags.b")]
        out = lines_with(events, {events[0].ts: writer()})
        assert out.count("            writer: cli 2.1.341 (nearest); 1 change for this client") == 1
        first = out.index("            writer: cli 2.1.341 (nearest); 1 change for this client")
        assert out.index(next(line for line in out if "flags.b" in line)) > first

    def test_each_pass_gets_its_own_line(self):
        a = event(id=1)
        b = event(id=2, ts="2026-12-10T06:00:00+00:00")
        out = lines_with(
            [a, b], {a.ts: writer(), b.ts: writer(kind="desktop", changes=3, how="launch")}
        )
        assert "            writer: desktop 2.1.341 (launch); 3 changes for this client" in out

    def test_a_profile_start_has_no_change_count(self):
        e = event()
        out = lines_with([e], {e.ts: writer(changes=None)})
        assert "            writer: cli 2.1.341 (nearest); profile start" in out

    def test_zero_changes_is_plural(self):
        e = event()
        out = lines_with([e], {e.ts: writer(changes=0)})
        assert "            writer: cli 2.1.341 (nearest); 0 changes for this client" in out

    def test_an_ambiguous_kind_shows_the_votes(self):
        e = event()
        w = writer(
            status="ambiguous_kind",
            kind=None,
            version=None,
            how=None,
            votes="cli=5 desktop=4",
            changes=None,
        )
        assert "            writer: ambiguous (cli=5 desktop=4)" in lines_with([e], {e.ts: w})

    def test_an_ambiguous_version_names_the_kind(self):
        e = event()
        w = writer(status="ambiguous_version", version=None, how=None, changes=None)
        assert "            writer: cli, version unknown" in lines_with([e], {e.ts: w})

    def test_not_a_fetch_shows_nothing(self):
        e = event()
        w = writer(status="not_a_fetch", kind=None, version=None, how=None, votes="", changes=None)
        assert lines_with([e], {e.ts: w}) == render([e], verbose=True)

    def test_an_event_without_a_pass_row_is_left_alone(self):
        e = event()
        assert lines_with([e], {"2020-01-01T00:00:00+00:00": writer()}) == render([e], verbose=True)


class TestWritersFromTheDatabase:
    @pytest.fixture
    def db(self, tmp_path, monkeypatch):
        import sqlite3

        from claude_growthbook_watcher.store import Store

        path = tmp_path / "cgw.db"
        monkeypatch.setenv("CGW_DB", str(path))
        with Store(path):
            pass
        conn = sqlite3.connect(path)
        conn.execute(
            "INSERT INTO events (id, ts, source, key, old_json, new_json, attribution)"
            " VALUES (1, '2026-12-10T05:30:01+00:00', 'flags', 'flags.a', 'false', 'true',"
            " 'server')"
        )
        conn.commit()
        conn.close()
        return path

    def test_the_writer_line_comes_from_flag_writers(self, db, capsys):
        import sqlite3

        from claude_growthbook_watcher.cli import main

        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO flag_writers (ts, watermark, status, kind, version, how, votes, changes)"
            " VALUES ('2026-12-10T05:30:01+00:00', 1, 'assigned', 'desktop', '2.1.341', 'running',"
            " 'cli=0 desktop=12', 2)"
        )
        conn.commit()
        conn.close()
        assert main(["report", "-v"]) == 0
        out = capsys.readouterr().out
        assert "writer: desktop 2.1.341 (running); 2 changes for this client" in out
        assert main(["report"]) == 0
        assert "writer:" not in capsys.readouterr().out

    def test_a_database_without_the_table_still_reports_and_gains_no_table(self, db, capsys):
        import sqlite3

        from claude_growthbook_watcher.cli import main

        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE flag_writers")
        conn.commit()
        conn.close()
        assert main(["report", "-v"]) == 0
        out = capsys.readouterr().out
        assert "flags.a" in out and "writer:" not in out
        conn = sqlite3.connect(db)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        assert "flag_writers" not in tables
