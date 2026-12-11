"""A settings change made while a session was starting is refined to `session_start` (ADR 0005).

The session's transcript does not exist when the change is attributed: Claude Code creates it at
the first prompt. So the change is stored as `unknown` and refined once the transcript appears.
"""

import json
import os
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_watch import write_settings

from claude_growthbook_watcher import watch
from claude_growthbook_watcher.refine import (
    REFINE_FOR,
    SessionOpening,
    latest_launch,
    match_session_start,
)
from claude_growthbook_watcher.sources import resolve_sources
from claude_growthbook_watcher.store import Store
from claude_growthbook_watcher.transcripts import session_openings
from claude_growthbook_watcher.watch import Collector, watch_loop

WHEN = datetime(2026, 12, 10, 19, 47, 13, tzinfo=UTC)
SID = "5e55e55e-0000-4000-8000-000000000001"


def secs(n: float, base: datetime = WHEN) -> datetime:
    return base + timedelta(seconds=n)


LAUNCHED = secs(-80)


class TestMatchSessionStart:
    def test_a_first_prompt_shortly_after_the_write_matches(self):
        opening = SessionOpening(SID, first_record=secs(-79), first_prompt=secs(33))
        found = match_session_start(WHEN, [opening], launched=LAUNCHED)
        assert found.kind == "session_start"
        assert found.detail == (
            f"inferred: a Claude Code process started 80s before the change, and session {SID} "
            "showed its first prompt 33s after it; likely a startup prompt"
        )

    def test_no_process_started_before_the_change_means_no_match(self):
        # Edit a setting, then launch claude: the commonest way to get this shape innocently.
        opening = SessionOpening(SID, first_record=secs(20), first_prompt=secs(33))
        assert match_session_start(WHEN, [opening], launched=None) is None

    def test_a_launch_after_the_change_is_not_a_launch_before_it(self):
        opening = SessionOpening(SID, first_record=secs(20), first_prompt=secs(33))
        assert match_session_start(WHEN, [opening], launched=secs(5)) is None

    def test_a_session_whose_first_prompt_came_before_the_write_does_not_match(self):
        opening = SessionOpening(SID, first_record=secs(-600), first_prompt=secs(-1))
        assert match_session_start(WHEN, [opening], launched=LAUNCHED) is None

    @pytest.mark.parametrize(("offset", "found"), [(300, True), (301, False)])
    def test_the_first_prompt_must_come_within_five_minutes(self, offset, found):
        opening = SessionOpening(SID, first_record=secs(offset), first_prompt=secs(offset))
        assert (match_session_start(WHEN, [opening], launched=LAUNCHED) is not None) is found

    def test_the_nearest_session_wins(self):
        late = SessionOpening("late", first_record=secs(200), first_prompt=secs(200))
        near = SessionOpening("near", first_record=secs(10), first_prompt=secs(10))
        assert "session near" in match_session_start(WHEN, [late, near], launched=LAUNCHED).detail

    def test_no_sessions_no_match(self):
        assert match_session_start(WHEN, [], launched=LAUNCHED) is None


def record(ts: datetime, kind: str = "user", **extra) -> dict:
    uuid = f"u{ts.timestamp()}"
    return {"type": kind, "sessionId": SID, "timestamp": ts.isoformat(), "uuid": uuid} | extra


def prompt(ts: datetime, text: str = "where were we?") -> dict:
    return record(ts, message={"role": "user", "content": text})


def hook(ts: datetime) -> dict:
    attachment = {"type": "hook_success", "hookEvent": "SessionStart"}
    return record(ts, "attachment", attachment=attachment)


def write_transcript(home: Path, records: list[dict], sid: str = SID) -> Path:
    path = home / ".claude" / "projects" / "-proj" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return path


class TestSessionOpenings:
    def test_reads_the_first_record_and_the_first_prompt(self, tmp_path):
        write_transcript(tmp_path, [hook(secs(-79)), prompt(secs(33)), prompt(secs(90))])
        assert session_openings(secs(-1), home=tmp_path) == [
            SessionOpening(SID, first_record=secs(-79), first_prompt=secs(33))
        ]

    def test_injected_and_meta_user_records_are_not_prompts(self, tmp_path):
        records = [
            prompt(secs(1), "<system-reminder>x</system-reminder>"),
            record(secs(2), isMeta=True, message={"role": "user", "content": "meta"}),
            prompt(secs(40)),
        ]
        write_transcript(tmp_path, records)
        [opening] = session_openings(WHEN, home=tmp_path)
        assert opening.first_prompt == secs(40)

    def test_a_file_untouched_since_the_write_is_skipped(self, tmp_path):
        path = write_transcript(tmp_path, [prompt(secs(-3600))])
        old = secs(-3600).timestamp()
        os.utime(path, (old, old))
        assert session_openings(WHEN, home=tmp_path) == []

    def test_a_session_without_any_prompt_is_skipped(self, tmp_path):
        write_transcript(tmp_path, [hook(secs(-5))])
        assert session_openings(secs(-10), home=tmp_path) == []

    def test_a_subagent_transcript_is_not_a_session(self, tmp_path):
        path = tmp_path / ".claude" / "projects" / "-proj" / SID / "subagents" / "agent-1.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(prompt(secs(30))) + "\n")
        assert session_openings(WHEN, home=tmp_path) == []

    def test_a_file_with_no_prompt_in_its_first_bytes_is_skipped(self, tmp_path):
        preamble = [hook(secs(1)) | {"pad": "x" * 500} for _ in range(10)]
        write_transcript(tmp_path, [*preamble, prompt(secs(30))])
        assert session_openings(WHEN, home=tmp_path, max_bytes=2000) == []
        assert len(session_openings(WHEN, home=tmp_path)) == 1

    def test_a_timestamp_without_a_zone_is_ignored(self, tmp_path):
        naive = hook(secs(1)) | {"timestamp": "2026-12-10T19:47:14"}
        write_transcript(tmp_path, [naive, prompt(secs(30))])
        [opening] = session_openings(WHEN, home=tmp_path)
        assert opening.first_record == secs(30)

    def test_a_missing_projects_directory_is_no_sessions(self, tmp_path):
        assert session_openings(WHEN, home=tmp_path) == []


class TestCollectorRefines:
    @pytest.fixture
    def home(self, tmp_path):
        (tmp_path / ".claude").mkdir()
        (tmp_path / ".claude.json").write_text(json.dumps({"cachedGrowthBookFeatures": {}}))
        write_settings(tmp_path, {"modelSettings": {"m": {"autoCompactWindow": "auto"}}})
        return tmp_path

    @pytest.fixture
    def launched(self, monkeypatch):
        """A Claude Code process started 80 s before whenever the collector asks."""
        monkeypatch.setattr(
            watch, "client_start_times", lambda: [datetime.now(UTC) - timedelta(seconds=80)]
        )

    @pytest.fixture
    def collector(self, home, tmp_path, launched):
        store = Store(tmp_path / "cgw.db")
        collector = Collector(store=store, sources=resolve_sources(home=home), home=home)
        collector.collect_all(startup=True)
        yield collector
        store.close()

    def change(self, collector, home) -> datetime:
        """Make an unexplained settings change and return when it was recorded."""
        write_settings(home, {"modelSettings": {"m": {"autoCompactWindow": 1000000}}})
        collector.collect_all()
        [event] = collector.store.query_events(source="settings")
        assert event.attribution == "unknown"
        return datetime.fromisoformat(event.ts)

    def test_a_session_that_opens_after_the_change_refines_it(self, collector, home):
        when = self.change(collector, home)
        write_transcript(home, [hook(secs(-79, when)), prompt(secs(33, when))])
        collector.refine(now=secs(40, when))
        [event] = collector.store.query_events(source="settings")
        assert event.attribution == "session_start"
        assert event.detail.startswith("inferred: a Claude Code process started")

    def test_nothing_changes_while_no_session_has_opened(self, collector, home):
        when = self.change(collector, home)
        collector.refine(now=secs(40, when))
        [event] = collector.store.query_events(source="settings")
        assert (event.attribution, event.detail) == ("unknown", None)

    def test_a_change_is_given_up_on_after_the_refine_period(self, collector, home):
        when = self.change(collector, home)
        collector.refine(now=when + REFINE_FOR + timedelta(seconds=1))
        write_transcript(home, [prompt(secs(33, when))])
        collector.refine(now=when + REFINE_FOR + timedelta(seconds=2))
        [event] = collector.store.query_events(source="settings")
        assert event.attribution == "unknown"

    def test_a_late_prompt_marker_refines_to_prompt(self, collector, home):
        when = self.change(collector, home)
        doc = {"cachedGrowthBookFeatures": {}, "lowerAutoWindowAnsweredBy": []}
        (home / ".claude.json").write_text(json.dumps(doc))
        collector.collect_all()
        doc["lowerAutoWindowAnsweredBy"] = ["11111111-1111-4111-8111-111111111111"]
        (home / ".claude.json").write_text(json.dumps(doc))
        collector.collect_all()
        collector.refine(now=secs(5, when))
        [event] = collector.store.query_events(source="settings")
        assert event.attribution == "prompt"

    def test_a_refined_event_is_not_refined_again(self, collector, home):
        when = self.change(collector, home)
        write_transcript(home, [prompt(secs(33, when))])
        collector.refine(now=secs(40, when))
        write_transcript(home, [prompt(secs(10, when))], sid="other")
        collector.refine(now=secs(50, when))
        [event] = collector.store.query_events(source="settings")
        assert SID in event.detail

    def test_without_a_recent_launch_a_new_session_does_not_explain_it(
        self, collector, home, monkeypatch
    ):
        monkeypatch.setattr(watch, "client_start_times", lambda: [])
        when = self.change(collector, home)
        write_transcript(home, [prompt(secs(33, when))])
        collector.refine(now=secs(40, when))
        [event] = collector.store.query_events(source="settings")
        assert event.attribution == "unknown"

    def test_a_prompt_for_one_key_and_a_session_start_for_the_rest(self, collector, home):
        write_settings(home, {"model": "a", "modelSettings": {"m": {"autoCompactWindow": "auto"}}})
        collector.collect_all()
        before = collector.store.latest_event_id()
        write_settings(home, {"model": "b", "modelSettings": {"m": {"autoCompactWindow": 1}}})
        collector.collect_all()
        when = datetime.fromisoformat(collector.store.query_events(after_id=before)[0].ts)
        doc = {"cachedGrowthBookFeatures": {}, "lowerAutoWindowAnsweredBy": []}
        (home / ".claude.json").write_text(json.dumps(doc))
        collector.collect_all()
        doc["lowerAutoWindowAnsweredBy"] = ["11111111-1111-4111-8111-111111111111"]
        (home / ".claude.json").write_text(json.dumps(doc))
        collector.collect_all()
        write_transcript(home, [prompt(secs(33, when))])
        collector.refine(now=secs(40, when))
        events = collector.store.query_events(source="settings", after_id=before)
        assert {e.key: e.attribution for e in events} == {
            "model": "session_start",
            "modelSettings.m.autoCompactWindow": "prompt",
        }

    def test_a_failing_refinement_still_expires_and_spares_the_others(
        self, collector, home, monkeypatch
    ):
        first = self.change(collector, home)
        write_settings(home, {"modelSettings": {"m": {"autoCompactWindow": 2}}})
        collector.collect_all()
        calls = []

        def broken(since, home):
            calls.append(since)
            raise OSError("boom")

        monkeypatch.setattr(watch, "session_openings", broken)
        collector.refine(now=secs(10, first))
        assert calls  # it was tried, and the failure did not escape
        collector.refine(now=first + REFINE_FOR + timedelta(seconds=60))
        assert collector._unexplained == []

    def test_refining_keeps_the_original_detail(self, collector, home, monkeypatch):
        monkeypatch.setattr(watch, "audit_available", lambda: True)
        when = self.change(collector, home)
        write_transcript(home, [prompt(secs(33, when))])
        collector.refine(now=secs(40, when))
        [event] = collector.store.query_events(source="settings")
        assert event.detail.startswith("auditd is available")
        assert "; inferred: a Claude Code process started" in event.detail

    def test_maybe_refine_is_rate_limited_and_idle_without_work(self, collector, home):
        ticks = iter([100.0, 105.0, 111.0])
        calls = []
        collector.refine = lambda now=None: calls.append(now) or 0
        collector.maybe_refine(clock=lambda: 0.0)  # nothing held: no work at all
        assert calls == []
        self.change(collector, home)
        for _ in range(3):
            collector.maybe_refine(clock=lambda: next(ticks))
        assert len(calls) == 2  # at 100 and 111; 105 is inside the interval

    def test_the_watch_loop_refines(self, collector, home, monkeypatch):
        stop = threading.Event()
        called = threading.Event()

        def refine_once(clock=None):
            called.set()
            stop.set()

        monkeypatch.setattr(collector, "maybe_refine", refine_once)
        threading.Timer(5, stop.set).start()
        watch_loop(collector, debounce=0.05, stop=stop)
        assert called.is_set()

    def test_a_startup_gap_is_never_refined(self, collector, home, tmp_path):
        write_settings(home, {"modelSettings": {"m": {"autoCompactWindow": 1}}})
        collector.collect_all(startup=True)
        [event] = collector.store.query_events(source="settings")
        when = datetime.fromisoformat(event.ts)
        write_transcript(home, [prompt(secs(20, when))])
        collector.refine(now=secs(30, when))
        [event] = collector.store.query_events(source="settings")
        assert event.attribution == "startup_gap"


class TestStoreRefine:
    def test_only_an_unknown_event_is_changed(self, tmp_path):
        from claude_growthbook_watcher.diff import Change

        store = Store(tmp_path / "cgw.db")
        store.commit("settings", {"a": 1, "b": 2}, [], ts=WHEN.isoformat())
        store.commit(
            "settings",
            {"a": 2, "b": 3},
            [Change("a", 1, 2, "changed"), Change("b", 2, 3, "changed")],
            ts=WHEN.isoformat(),
            attribution="unknown",
            overrides={"b": ("command", "x")},
        )
        ids = [e.id for e in store.query_events()]
        assert store.refine_events(ids, "session_start", "why") == 1
        by_key = {e.key: (e.attribution, e.detail) for e in store.query_events()}
        assert by_key == {"a": ("session_start", "why"), "b": ("command", "x")}
        store.close()


class TestLatestLaunch:
    def test_the_latest_start_within_ten_minutes_before(self):
        starts = [secs(-3600), secs(-500), secs(-80), secs(30)]
        assert latest_launch(WHEN, starts) == secs(-80)

    def test_none_in_the_window(self):
        assert latest_launch(WHEN, [secs(-601), secs(1)]) is None
