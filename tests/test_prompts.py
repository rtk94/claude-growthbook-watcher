"""Settings changes made by accepting one of Claude Code's prompts are `prompt` (ADR 0005)."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from test_watch import FETCH_A, _atomic_write, write_settings

from claude_growthbook_watcher.diff import MISSING
from claude_growthbook_watcher.prompts import extract_prompts, marker_for, match_prompt
from claude_growthbook_watcher.sources import resolve_sources
from claude_growthbook_watcher.store import Store
from claude_growthbook_watcher.watch import Collector

NOW = datetime(2026, 12, 10, 19, 47, 13, tzinfo=UTC)
ACCOUNT_A = "11111111-1111-4111-8111-111111111111"
ACCOUNT_B = "22222222-2222-4222-8222-222222222222"
ANSWERED = "prompt.lowerAutoWindowAnsweredBy"


@dataclass(frozen=True)
class Stored:
    """A stored `prompts` event, as `match_prompt` sees it."""

    ts: str
    key: str
    old: Any
    new: Any


def at(seconds: float) -> str:
    return (NOW + timedelta(seconds=seconds)).isoformat()


class TestExtract:
    def test_each_marker_list_becomes_its_length(self):
        doc = {
            "lowerAutoWindowAskedOf": [ACCOUNT_A, ACCOUNT_B],
            "lowerAutoWindowAnsweredBy": [ACCOUNT_A],
            "lowerAutoWindowToldTo": [],
            "cachedGrowthBookFeatures": {"f": True},
            "numStartups": 12,
        }
        assert extract_prompts(doc) == {
            "prompt.lowerAutoWindowAskedOf": 2,
            ANSWERED: 1,
            "prompt.lowerAutoWindowToldTo": 0,
        }

    def test_account_ids_are_never_extracted(self):
        doc = {"lowerAutoWindowAnsweredBy": [ACCOUNT_A], "lowerAutoWindowTriedOn": [ACCOUNT_B]}
        text = json.dumps(extract_prompts(doc))
        assert ACCOUNT_A not in text and ACCOUNT_B not in text

    def test_an_absent_marker_is_not_a_key(self):
        assert extract_prompts({}) == {}

    def test_a_marker_that_is_not_a_list_is_none_and_the_others_still_count(self):
        doc = {"lowerAutoWindowAnsweredBy": "x", "lowerAutoWindowAskedOf": [ACCOUNT_A]}
        assert extract_prompts(doc) == {ANSWERED: None, "prompt.lowerAutoWindowAskedOf": 1}


class TestMarkerFor:
    @pytest.mark.parametrize(
        "key",
        ["autoCompactWindow", "modelSettings.claude-opus-5.autoCompactWindow"],
    )
    def test_the_auto_window_answer_explains_the_auto_compact_keys(self, key):
        assert marker_for(key).key == "lowerAutoWindowAnsweredBy"

    @pytest.mark.parametrize(
        "key", ["model", "effortLevel", "modelSettings.claude-opus-5.effortLevel"]
    )
    def test_other_settings_have_no_marker(self, key):
        assert marker_for(key) is None


class TestMatchPrompt:
    KEY = "modelSettings.claude-opus-5.autoCompactWindow"

    def test_an_answer_just_before_the_write_matches(self):
        found = match_prompt(self.KEY, NOW, [Stored(at(-0.4), ANSWERED, 0, 1)])
        assert found.kind == "prompt"
        assert found.detail == (
            f"accepted the auto-compact window prompt "
            f"(lowerAutoWindowAnsweredBy 0 → 1 at {at(-0.4)}, -0.40s)"
        )

    def test_an_answer_just_after_the_write_matches(self):
        # Only reachable when an unknown event is refined later; a single pass collects prompts
        # before settings.
        assert match_prompt(self.KEY, NOW, [Stored(at(3), ANSWERED, 0, 1)]) is not None

    def test_a_marker_that_first_appears_counts_as_growth(self):
        found = match_prompt(self.KEY, NOW, [Stored(at(-1), ANSWERED, MISSING, 1)])
        assert "lowerAutoWindowAnsweredBy absent → 1" in found.detail

    @pytest.mark.parametrize("offset", [-15.5, 15.5])
    def test_an_answer_outside_the_window_does_not_match(self, offset):
        assert match_prompt(self.KEY, NOW, [Stored(at(offset), ANSWERED, 0, 1)]) is None

    def test_a_shrinking_marker_is_not_an_answer(self):
        assert match_prompt(self.KEY, NOW, [Stored(at(-1), ANSWERED, 1, 0)]) is None

    def test_the_prompt_being_shown_is_not_an_answer(self):
        shown = Stored(at(-1), "prompt.lowerAutoWindowAskedOf", 1, 2)
        assert match_prompt(self.KEY, NOW, [shown]) is None

    def test_an_answer_does_not_explain_an_unrelated_setting(self):
        assert match_prompt("model", NOW, [Stored(at(-1), ANSWERED, 0, 1)]) is None

    def test_the_nearest_answer_wins(self):
        events = [Stored(at(-9), ANSWERED, 0, 1), Stored(at(2), ANSWERED, 1, 2)]
        assert "1 → 2" in match_prompt(self.KEY, NOW, events).detail


def write_claude_json(home, markers: dict[str, list[str]]) -> None:
    doc = {
        "cachedGrowthBookFeatures": {"f": True},
        "cachedFeatureFlags": {"f": True},
        "cachedGrowthBookFeaturesAt": FETCH_A,
        **markers,
    }
    _atomic_write(home / ".claude.json", doc)


AUTO = {"autoCompactWindow": "auto"}
BEFORE = {
    "model": "claude-opus-5",
    "modelSettings": {"claude-opus-5": AUTO, "claude-sonnet-5": AUTO},
}
SHOWN = {"lowerAutoWindowAskedOf": [ACCOUNT_A], "lowerAutoWindowAnsweredBy": []}
ANSWER = {"lowerAutoWindowAskedOf": [ACCOUNT_A], "lowerAutoWindowAnsweredBy": [ACCOUNT_A]}


def accepted(model: str = "claude-opus-5") -> dict[str, Any]:
    window = {"autoCompactWindow": 1000000}
    return {"model": model, "modelSettings": {"claude-opus-5": window, "claude-sonnet-5": window}}


class TestCollector:
    @pytest.fixture
    def home(self, tmp_path):
        (tmp_path / ".claude").mkdir()
        write_claude_json(tmp_path, SHOWN)
        write_settings(tmp_path, BEFORE)
        return tmp_path

    @pytest.fixture
    def collector(self, home, tmp_path):
        store = Store(tmp_path / "cgw.db")
        collector = Collector(store=store, sources=resolve_sources(home=home), home=home)
        collector.collect_all(startup=True)
        yield collector
        store.close()

    def run(self, collector):
        before = collector.store.latest_event_id()
        collector.collect_all()
        return collector.store.query_events(after_id=before)

    def test_the_first_pass_records_a_baseline_without_events(self, collector):
        assert collector.store.query_events(source="prompts") == []
        assert collector.store.load_state("prompts") == {
            "prompt.lowerAutoWindowAskedOf": 1,
            ANSWERED: 0,
        }

    def test_accepting_the_prompt_attributes_the_window_change_to_it(self, collector, home):
        write_claude_json(home, ANSWER)
        write_settings(home, accepted())
        events = self.run(collector)
        settings = [e for e in events if e.source == "settings"]
        assert len(settings) == 2
        assert {e.attribution for e in settings} == {"prompt"}
        assert all("accepted the auto-compact window prompt" in e.detail for e in settings)

    def test_the_marker_event_itself_is_a_prompt_event(self, collector, home):
        write_claude_json(home, ANSWER)
        events = self.run(collector)
        assert [(e.source, e.key, e.old, e.new, e.attribution) for e in events] == [
            ("prompts", ANSWERED, 0, 1, "prompt")
        ]

    def test_a_marker_change_is_not_a_flag_change(self, collector, home):
        write_claude_json(home, ANSWER)
        events = self.run(collector)
        assert not [e for e in events if e.source == "flags"]

    def test_an_unrelated_setting_in_the_same_write_is_not_explained(self, collector, home):
        write_claude_json(home, ANSWER)
        write_settings(home, accepted(model="claude-sonnet-5"))
        by_key = {e.key: e.attribution for e in self.run(collector) if e.source == "settings"}
        assert by_key.pop("model") == "unknown"
        assert set(by_key.values()) == {"prompt"}

    def test_a_hand_edit_without_an_answer_stays_unknown(self, collector, home):
        write_settings(home, accepted())
        events = self.run(collector)
        assert {e.attribution for e in events} == {"unknown"}

    def test_an_answer_long_before_the_edit_does_not_explain_it(self, collector, home):
        write_claude_json(home, ANSWER)
        self.run(collector)
        old = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        collector.store._conn.execute("UPDATE events SET ts = ? WHERE source = 'prompts'", (old,))
        collector.store._conn.commit()
        write_settings(home, accepted())
        events = self.run(collector)
        assert {e.attribution for e in events} == {"unknown"}

    def test_a_marker_only_write_records_no_fetch_time_for_prompts(self, collector, home):
        write_claude_json(home, ANSWER)
        self.run(collector)
        assert collector.store.get_marker("fetched_ms.prompts") is None

    def test_an_answer_and_an_edit_found_at_startup_are_not_matched(self, collector, home):
        # Both get the startup pass's timestamp, so their real order and distance are unknown.
        write_claude_json(home, ANSWER)
        write_settings(home, accepted())
        before = collector.store.latest_event_id()
        collector.collect_all(startup=True)
        events = collector.store.query_events(after_id=before)
        assert {(e.source, e.attribution) for e in events} == {
            ("prompts", "prompt"),
            ("settings", "startup_gap"),
        }
        assert all("startup: first seen" in e.detail and "None" not in e.detail for e in events)

    def test_a_matched_command_is_not_overridden_by_an_answer(self, collector, home, monkeypatch):
        from claude_growthbook_watcher import watch
        from claude_growthbook_watcher.attribute import CommandEvent

        command = CommandEvent("/model", datetime.now(UTC), "s", None)
        monkeypatch.setattr(watch, "recent_command_events", lambda now, home: [command])
        write_claude_json(home, ANSWER)
        write_settings(home, accepted())
        events = [e for e in self.run(collector) if e.source == "settings"]
        assert {e.attribution for e in events} == {"command"}
