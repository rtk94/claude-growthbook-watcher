"""Extraction is pure: source JSON in, flat {key: scalar} out."""

import pytest

from claude_growthbook_watcher.extract import (
    MalformedSource,
    extract_flags,
    extract_settings,
    fetched_at_ms,
    flatten,
)


class TestFlatten:
    def test_scalar_is_its_own_leaf(self):
        assert flatten(True, "f.x") == {"f.x": True}
        assert flatten("off", "f.x") == {"f.x": "off"}
        assert flatten(0.05, "f.x") == {"f.x": 0.05}

    def test_false_and_null_are_kept_as_values(self):
        # The flag-watch hook learned this the hard way: jq paths(scalars) drops them.
        assert flatten(False, "f.x") == {"f.x": False}
        assert flatten(None, "f.x") == {"f.x": None}

    def test_empty_containers_are_leaves(self):
        assert flatten({}, "f.x") == {"f.x": {}}
        assert flatten([], "f.x") == {"f.x": []}

    def test_nested_dict_is_flattened_with_dotted_keys(self):
        assert flatten({"a": {"b": 1}, "c": False}, "f.x") == {"f.x.a.b": 1, "f.x.c": False}

    def test_nonempty_list_stays_one_leaf(self):
        # Membership lists (denylists, model lists) would emit fake per-index events.
        value = ["agent", "http"]
        assert flatten(value, "f.x") == {"f.x": value}

    def test_list_of_dicts_stays_one_leaf(self):
        value = [{"plugin": "discord"}, {"plugin": "telegram"}]
        assert flatten(value, "f.x") == {"f.x": value}


class TestExtractFlags:
    def test_every_flag_is_tracked_under_a_flags_prefix(self, flags_a):
        flat = extract_flags(flags_a)
        assert flat["flags.tengu_velvet_hammer_opus_5"] is False
        assert flat["flags.tengu_harbor_owl"] == "off"
        assert flat["flags.tengu_velvet_marble"] == 64

    def test_nested_flag_object_is_flattened(self, flags_a):
        flat = extract_flags(flags_a)
        assert flat["flags.tengu_1p_event_batch_config.maxQueueSize"] == 8192

    def test_empty_object_flag_is_kept(self, flags_a):
        assert extract_flags(flags_a)["flags.tengu_velvet_ibis"] == {}

    def test_null_and_false_flags_are_present(self, flags_a):
        flat = extract_flags(flags_a)
        assert "flags.tengu_null_flag" in flat
        assert flat["flags.tengu_null_flag"] is None
        assert flat["flags.tengu_false"] is False

    def test_experiment_data_is_flattened_under_its_own_prefix(self, flags_a):
        flat = extract_flags(flags_a)
        assert flat["experiment.tengu_amber_prism.variationId"] == 1
        assert flat["experiment.tengu_amber_prism.value"] is True

    def test_unpin_launch_effort_keys_are_tracked(self, flags_a, flags_b):
        assert extract_flags(flags_a)["unpin.unpinOpus48LaunchEffort"] is True
        assert extract_flags(flags_b)["unpin.unpinOpus5LaunchEffort"] is False

    def test_mirror_divergence_is_a_tracked_synthetic_key(self, flags_a, flags_b):
        # cachedFeatureFlags duplicates cachedGrowthBookFeatures today; notice if that ends.
        assert extract_flags(flags_a)["meta.mirror_diverged"] is False
        assert extract_flags(flags_b)["meta.mirror_diverged"] is True

    def test_mirror_divergence_is_type_strict(self):
        # A plain != would call 1 and true equal and miss exactly the divergence we watch for.
        doc = {"cachedGrowthBookFeatures": {"f": 1}, "cachedFeatureFlags": {"f": True}}
        assert extract_flags(doc)["meta.mirror_diverged"] is True

    def test_mirror_divergence_ignores_array_order(self):
        # Must follow the same rule as the diff layer, which calls a reorder no change.
        doc = {
            "cachedGrowthBookFeatures": {"f": ["a", "b"]},
            "cachedFeatureFlags": {"f": ["b", "a"]},
        }
        assert extract_flags(doc)["meta.mirror_diverged"] is False

    def test_mirror_divergence_sees_a_nested_difference(self):
        doc = {
            "cachedGrowthBookFeatures": {"f": {"sub": 1}},
            "cachedFeatureFlags": {"f": {"sub": 2}},
        }
        assert extract_flags(doc)["meta.mirror_diverged"] is True

    def test_a_dot_in_a_flag_name_cannot_collide_with_a_nested_path(self):
        # Flag names are Anthropic's to choose; an unescaped dot would drop one of these values.
        doc = {"cachedGrowthBookFeatures": {"a": {"b": 1}, "a.b": 2}}
        flat = extract_flags(doc)
        assert flat["flags.a.b"] == 1
        assert flat["flags.a\\.b"] == 2

    def test_a_dot_in_a_nested_subkey_is_escaped_too(self):
        doc = {"cachedGrowthBookFeatures": {"f": {"x.y": 1}}}
        assert extract_flags(doc)["flags.f.x\\.y"] == 1

    def test_a_backslash_in_a_name_is_escaped(self):
        doc = {"cachedGrowthBookFeatures": {"a\\b": 1}}
        assert extract_flags(doc)["flags.a\\\\b"] == 1

    def test_untracked_noisy_keys_are_ignored(self, flags_a):
        flat = extract_flags(flags_a)
        assert not any("numStartups" in k for k in flat)
        assert not any("userID" in k for k in flat)

    def test_fetch_time_is_not_a_tracked_key(self, flags_a):
        # It moves on every fetch; it rides on the event instead of generating one.
        assert not any("FeaturesAt" in k for k in extract_flags(flags_a))

    def test_missing_caches_yield_only_synthetic_key(self):
        assert extract_flags({}) == {"meta.mirror_diverged": False}


class TestMalformedSource:
    """A half-written read must abort, not look like "every flag was withdrawn"."""

    @pytest.mark.parametrize(
        "doc",
        [
            {"cachedGrowthBookFeatures": ["x"]},
            {"cachedGrowthBookFeatures": "truncated"},
            {"cachedGrowthBookFeatures": None},
            {"cachedExperimentData": 3},
            {"cachedFeatureFlags": []},
        ],
    )
    def test_a_non_object_container_raises(self, doc):
        with pytest.raises(MalformedSource):
            extract_flags(doc)

    def test_a_non_object_settings_container_raises(self):
        with pytest.raises(MalformedSource):
            extract_settings({"modelSettings": ["high"]})
        with pytest.raises(MalformedSource):
            extract_settings({"env": "MODEL=x"})

    def test_an_absent_container_is_not_malformed(self):
        assert extract_flags({"numStartups": 1}) == {"meta.mirror_diverged": False}
        assert extract_settings({"model": "claude-opus-5"}) == {"model": "claude-opus-5"}


class TestFetchedAt:
    def test_fetch_time_is_read_as_epoch_milliseconds(self, flags_a):
        assert fetched_at_ms(flags_a) == 1796876718321

    def test_absent_fetch_time_is_none(self):
        assert fetched_at_ms({}) is None


class TestExtractSettings:
    def test_model_and_effort_pins_are_tracked(self, settings_b):
        flat = extract_settings(settings_b)
        assert flat["model"] == "claude-opus-5"
        assert flat["effortLevel"] == "high"
        assert flat["modelSettings.claude-opus-5.effortLevel"] == "max"

    def test_switch_models_on_flag_is_tracked(self, settings_a):
        # The one setting that decides whether a server flag may change the model.
        assert extract_settings(settings_a)["switchModelsOnFlag"] is False

    def test_auto_compact_window_is_tracked(self, settings_a):
        flat = extract_settings(settings_a)
        assert flat["autoCompactWindow"] == 250000
        assert flat["modelSettings.claude-fable-5-2.autoCompactWindow"] == "auto"

    def test_effort_related_env_is_tracked(self, settings_a):
        assert extract_settings(settings_a)["env.MAX_THINKING_TOKENS"] == "8000"

    def test_unrelated_settings_are_ignored(self, settings_a):
        flat = extract_settings(settings_a)
        assert not any(k.startswith("permissions") for k in flat)
        assert "outputStyle" not in flat
        assert "env.BASH_MAX_OUTPUT_LENGTH" not in flat

    def test_absent_keys_are_absent_not_null(self, settings_a):
        assert "effortLevel" not in extract_settings(settings_a)

    def test_empty_settings_extract_to_nothing(self):
        assert extract_settings({}) == {}


@pytest.mark.parametrize("source", ["flags", "settings"])
def test_extraction_is_deterministic(source, flags_a, settings_a):
    fn, doc = (extract_flags, flags_a) if source == "flags" else (extract_settings, settings_a)
    assert fn(doc) == fn(doc)
