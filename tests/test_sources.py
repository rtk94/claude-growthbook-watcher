"""Reading the sources: resolve symlinks, survive a half-written file, never write."""

import json

import pytest

from claude_growthbook_watcher.sources import (
    SourceUnavailable,
    read_json,
    resolve_sources,
)


class TestReadJson:
    def test_reads_an_object(self, tmp_path):
        path = tmp_path / "a.json"
        path.write_text('{"a": 1}')
        assert read_json(path) == {"a": 1}

    def test_a_missing_file_is_unavailable(self, tmp_path):
        with pytest.raises(SourceUnavailable):
            read_json(tmp_path / "nope.json")

    def test_a_truncated_file_is_retried_then_unavailable(self, tmp_path):
        path = tmp_path / "a.json"
        path.write_text('{"a": 1')  # Claude Code mid-rewrite
        slept = []
        with pytest.raises(SourceUnavailable):
            read_json(path, attempts=3, delay=0.01, sleep=slept.append)
        assert len(slept) == 2  # no sleep after the final attempt

    def test_a_file_that_becomes_valid_is_read_on_retry(self, tmp_path):
        path = tmp_path / "a.json"
        path.write_text('{"a": 1')

        def fix(_delay):
            path.write_text('{"a": 2}')

        assert read_json(path, attempts=3, delay=0.01, sleep=fix) == {"a": 2}

    def test_a_json_array_is_unavailable_not_a_crash(self, tmp_path):
        path = tmp_path / "a.json"
        path.write_text("[1, 2]")
        with pytest.raises(SourceUnavailable):
            read_json(path)

    def test_reading_does_not_modify_the_file(self, tmp_path):
        path = tmp_path / "a.json"
        path.write_text('{"a": 1}')
        before = path.stat().st_mtime_ns, path.stat().st_size
        read_json(path)
        assert (path.stat().st_mtime_ns, path.stat().st_size) == before

    def test_no_sidecar_files_are_created(self, tmp_path):
        path = tmp_path / "a.json"
        path.write_text('{"a": 1}')
        read_json(path)
        assert [p.name for p in tmp_path.iterdir()] == ["a.json"]


class TestResolveSources:
    def test_finds_all_three_sources(self, tmp_path):
        (tmp_path / ".claude").mkdir()
        (tmp_path / ".claude.json").write_text("{}")
        (tmp_path / ".claude" / "settings.json").write_text("{}")
        sources = {s.name: s for s in resolve_sources(home=tmp_path)}
        assert set(sources) == {"flags", "prompts", "settings"}
        assert sources["flags"].path == sources["prompts"].path == tmp_path / ".claude.json"

    def test_a_symlinked_settings_file_is_resolved(self, tmp_path):
        # ~/.claude/settings.json is a symlink into a dotfiles repo; inotify must watch
        # the directory the writes actually land in, not the symlink's own directory.
        (tmp_path / ".claude").mkdir()
        (tmp_path / ".claude.json").write_text("{}")
        real = tmp_path / "config-repo" / "settings.json"
        real.parent.mkdir()
        real.write_text("{}")
        (tmp_path / ".claude" / "settings.json").symlink_to(real)
        sources = {s.name: s for s in resolve_sources(home=tmp_path)}
        assert sources["settings"].path == real

    def test_each_source_extracts_its_own_keys(self, tmp_path):
        (tmp_path / ".claude").mkdir()
        (tmp_path / ".claude.json").write_text(
            json.dumps({"cachedGrowthBookFeatures": {"f": True}})
        )
        (tmp_path / ".claude" / "settings.json").write_text(json.dumps({"model": "claude-opus-5"}))
        for source in resolve_sources(home=tmp_path):
            flat = source.extract(read_json(source.path))
            if source.name == "flags":
                assert flat["flags.f"] is True
            elif source.name == "prompts":
                assert flat == {}
            else:
                assert flat == {"model": "claude-opus-5"}

    def test_a_missing_settings_file_is_still_listed(self, tmp_path):
        # The watcher must come up and wait, not refuse to start.
        (tmp_path / ".claude.json").write_text("{}")
        names = {s.name for s in resolve_sources(home=tmp_path)}
        assert names == {"flags", "prompts", "settings"}
