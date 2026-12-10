"""Finding the running Claude Code version without spawning a process."""

from claude_growthbook_watcher.version import claude_code_version


def _install(home, version: str) -> None:
    target = home / ".local" / "share" / "claude" / "versions" / version
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\n")
    link = home / ".local" / "bin" / "claude"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)


def test_version_comes_from_the_launcher_symlink(tmp_path):
    _install(tmp_path, "2.1.341")
    assert claude_code_version(home=tmp_path) == "2.1.341"


def test_a_non_version_symlink_target_is_ignored(tmp_path):
    target = tmp_path / ".local" / "bin" / "claude-real"
    target.parent.mkdir(parents=True)
    target.write_text("")
    (tmp_path / ".local" / "bin" / "claude").symlink_to(target)
    assert claude_code_version(home=tmp_path) is None


def test_falls_back_to_the_config_cache(tmp_path):
    doc = {"lastClawdEntranceVersion": "2.1.340"}
    assert claude_code_version(home=tmp_path, flags_doc=doc) == "2.1.340"


def test_the_symlink_wins_over_the_config_cache(tmp_path):
    # The config key records a version that was *seen*, so it can lag behind an update.
    _install(tmp_path, "2.1.341")
    assert claude_code_version(home=tmp_path, flags_doc={"lastClawdEntranceVersion": "2.1.9"}) == (
        "2.1.341"
    )


def test_unknown_when_nothing_is_available(tmp_path):
    assert claude_code_version(home=tmp_path) is None


def test_a_bogus_config_value_is_ignored(tmp_path):
    assert claude_code_version(home=tmp_path, flags_doc={"lastClawdEntranceVersion": 3}) is None
