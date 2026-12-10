"""Diffing is pure: two flat states in, a sorted list of changes out."""

from claude_growthbook_watcher.diff import MISSING, Change, diff_states
from claude_growthbook_watcher.extract import extract_flags, extract_settings


def keys(changes: list[Change]) -> list[str]:
    return [c.key for c in changes]


def by_key(changes: list[Change], key: str) -> Change:
    (match,) = [c for c in changes if c.key == key]
    return match


class TestDiffStates:
    def test_identical_states_produce_no_changes(self, flags_a):
        state = extract_flags(flags_a)
        assert diff_states(state, state) == []

    def test_changed_value_reports_old_and_new(self):
        (change,) = diff_states({"a": False}, {"a": True})
        assert change == Change(key="a", old=False, new=True, kind="changed")

    def test_added_key_has_missing_as_old(self):
        (change,) = diff_states({}, {"a": 1})
        assert change == Change(key="a", old=MISSING, new=1, kind="added")

    def test_removed_key_has_missing_as_new(self):
        (change,) = diff_states({"a": 1}, {})
        assert change == Change(key="a", old=1, new=MISSING, kind="removed")

    def test_null_value_is_distinct_from_absence(self):
        (change,) = diff_states({"a": None}, {})
        assert change.kind == "removed"
        assert change.old is None
        (change,) = diff_states({}, {"a": None})
        assert change.kind == "added"
        assert change.new is None

    def test_false_to_absent_is_a_change(self):
        assert diff_states({"a": False}, {}) != []

    def test_changes_are_sorted_by_key(self):
        changes = diff_states({}, {"c": 1, "a": 1, "b": 1})
        assert keys(changes) == ["a", "b", "c"]

    def test_zero_and_false_are_not_conflated(self):
        (change,) = diff_states({"a": 0}, {"a": False})
        assert change.kind == "changed"

    def test_one_and_true_are_not_conflated(self):
        (change,) = diff_states({"a": 1}, {"a": True})
        assert change.kind == "changed"

    def test_empty_dict_to_populated_dict_is_seen(self, flags_a, flags_b):
        changes = diff_states(extract_flags(flags_a), extract_flags(flags_b))
        assert by_key(changes, "flags.tengu_velvet_ibis") == Change(
            key="flags.tengu_velvet_ibis", old={}, new=MISSING, kind="removed"
        )
        assert by_key(changes, "flags.tengu_velvet_ibis.activated").kind == "added"


class TestListComparison:
    def test_reordered_list_is_not_a_change(self):
        # Membership lists churn order; a reorder event would be pure noise.
        assert diff_states({"a": ["team", "enterprise"]}, {"a": ["enterprise", "team"]}) == []

    def test_reordered_list_of_dicts_is_not_a_change(self):
        old = {"a": [{"p": "discord"}, {"p": "telegram"}]}
        new = {"a": [{"p": "telegram"}, {"p": "discord"}]}
        assert diff_states(old, new) == []

    def test_added_member_is_a_change(self):
        (change,) = diff_states({"a": ["agent"]}, {"a": ["agent", "http"]})
        assert change.kind == "changed"
        assert change.new == ["agent", "http"]

    def test_duplicate_count_change_is_a_change(self):
        assert diff_states({"a": ["x"]}, {"a": ["x", "x"]}) != []

    def test_empty_list_to_member_is_a_change(self):
        assert diff_states({"a": []}, {"a": ["x"]}) != []

    def test_stored_value_keeps_the_order_actually_seen(self):
        (change,) = diff_states({"a": ["b", "a"]}, {"a": ["c", "b", "a"]})
        assert change.new == ["c", "b", "a"]


class TestNonFiniteFloats:
    """json.loads accepts a bare NaN, and NaN != NaN would emit an event on every read."""

    def test_nan_equals_itself(self):
        nan = float("nan")
        assert diff_states({"a": nan}, {"a": nan}) == []

    def test_two_separate_nans_are_equal(self):
        assert diff_states({"a": float("nan")}, {"a": float("nan")}) == []

    def test_nan_inside_an_array_is_equal(self):
        assert diff_states({"a": [float("nan")]}, {"a": [float("nan")]}) == []

    def test_nan_to_a_number_is_a_change(self):
        assert diff_states({"a": float("nan")}, {"a": 1.0}) != []

    def test_infinity_is_handled(self):
        inf = float("inf")
        assert diff_states({"a": inf}, {"a": inf}) == []
        assert diff_states({"a": inf}, {"a": float("-inf")}) != []

    def test_ordinary_floats_still_compare(self):
        assert diff_states({"a": 0.05}, {"a": 0.05}) == []
        assert diff_states({"a": 0.05}, {"a": 0.1}) != []


class TestRealisticFixtureDiff:
    def test_flag_fixture_diff_names_exactly_the_real_changes(self, flags_a, flags_b):
        changes = diff_states(extract_flags(flags_a), extract_flags(flags_b))
        assert keys(changes) == [
            "experiment.tengu_amber_prism.value",
            "experiment.tengu_amber_prism.variationId",
            "flags.tengu_1p_event_batch_config.maxQueueSize",
            "flags.tengu_gone",
            "flags.tengu_new",
            "flags.tengu_velvet_hammer_opus_5",
            "flags.tengu_velvet_ibis",
            "flags.tengu_velvet_ibis.activated",
            "flags.tengu_velvet_moth",
            "flags.tengu_woven_ladder",
            "meta.mirror_diverged",
            "unpin.unpinOpus5LaunchEffort",
        ]

    def test_settings_fixture_diff_names_exactly_the_real_changes(self, settings_a, settings_b):
        changes = diff_states(extract_settings(settings_a), extract_settings(settings_b))
        assert keys(changes) == [
            "effortLevel",
            "env.MAX_THINKING_TOKENS",
            "model",
            "modelSettings.claude-fable-5-2.autoCompactWindow",
            "modelSettings.claude-fable-5-2.effortLevel",
            "modelSettings.claude-opus-5.effortLevel",
            "switchModelsOnFlag",
        ]
