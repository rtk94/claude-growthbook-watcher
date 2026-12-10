"""`cgw install-unit` writes a systemd user unit. It never starts anything."""

import pytest

from claude_growthbook_watcher.unit import (
    MARKER,
    UnitExists,
    install_unit,
    settings_read_only_paths,
    unit_path,
    unit_text,
)


@pytest.fixture(autouse=True)
def _no_xdg(monkeypatch):
    """Belt and braces: no test here may reach the real unit directory."""
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)


def test_the_unit_runs_cgw_watch():
    text = unit_text(exec_path="/opt/venv/bin/cgw")
    assert "ExecStart=/opt/venv/bin/cgw watch" in text


def test_the_unit_restarts_on_failure():
    text = unit_text(exec_path="/opt/venv/bin/cgw")
    assert "Restart=on-failure" in text


def test_the_unit_makes_the_sources_read_only_in_the_kernel():
    """Defence in depth for the project's one hard rule: never write a Claude Code file."""
    text = unit_text(exec_path="/opt/venv/bin/cgw")
    assert "ReadOnlyPaths=" in text
    assert "-%h/.claude.json" in text


def test_optional_paths_are_prefixed_so_a_missing_one_does_not_fail_the_unit():
    for path in unit_text(exec_path="/x/cgw").partition("ReadOnlyPaths=")[2].split("\n")[0].split():
        assert path.startswith("-"), path


def test_the_db_path_is_passed_when_given():
    text = unit_text(exec_path="/x/cgw", db_path="/var/lib/cgw.db")
    assert "ExecStart=/x/cgw --db /var/lib/cgw.db watch" in text


def test_install_writes_to_the_user_unit_directory(tmp_path):
    written = install_unit(home=tmp_path, exec_path="/x/cgw")
    assert written == tmp_path / ".config" / "systemd" / "user" / "cgw.service"
    assert "ExecStart=/x/cgw watch" in written.read_text()


def test_install_is_idempotent(tmp_path):
    install_unit(home=tmp_path, exec_path="/x/cgw")
    again = install_unit(home=tmp_path, exec_path="/x/cgw")
    assert "ExecStart=/x/cgw watch" in again.read_text()


def test_install_refuses_to_clobber_a_unit_it_did_not_write(tmp_path):
    path = unit_path(home=tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("# hand-rolled by Rich\n[Service]\nExecStart=/usr/bin/true\n")
    with pytest.raises(UnitExists):
        install_unit(home=tmp_path, exec_path="/x/cgw")
    assert "hand-rolled by Rich" in path.read_text()


def test_force_replaces_a_foreign_unit(tmp_path):
    path = unit_path(home=tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("# mine\n")
    install_unit(home=tmp_path, exec_path="/x/cgw", force=True)
    assert "ExecStart=/x/cgw watch" in path.read_text()


def test_a_unit_we_generated_is_replaced_without_force(tmp_path):
    """Reinstalling from a different location must not accuse the user of editing it."""
    first = install_unit(home=tmp_path, exec_path="/old/venv/bin/cgw")
    assert first.read_text().startswith(MARKER)
    install_unit(home=tmp_path, exec_path="/new/venv/bin/cgw")
    assert "ExecStart=/new/venv/bin/cgw watch" in first.read_text()


def test_the_marker_tells_the_reader_to_use_a_drop_in(tmp_path):
    text = install_unit(home=tmp_path, exec_path="/x/cgw").read_text()
    assert "systemctl --user edit cgw" in text


def test_no_temporary_file_is_left_behind(tmp_path):
    written = install_unit(home=tmp_path, exec_path="/x/cgw")
    assert not [path for path in written.parent.iterdir() if path.name.endswith(".tmp")]


def test_xdg_config_home_is_honoured_when_no_home_is_given(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    assert unit_path() == tmp_path / "cfg" / "systemd" / "user" / "cgw.service"


def test_an_explicit_home_wins_over_xdg_config_home(tmp_path, monkeypatch):
    """Otherwise a caller that passed a temporary directory writes into the real one."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "real-config"))
    assert unit_path(home=tmp_path) == tmp_path / ".config" / "systemd" / "user" / "cgw.service"


def test_installing_with_an_explicit_home_never_touches_xdg(tmp_path, monkeypatch):
    elsewhere = tmp_path / "real-config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(elsewhere))
    install_unit(home=tmp_path / "fake-home", exec_path="/x/cgw")
    assert not elsewhere.exists()


def test_installing_does_not_run_systemctl(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("install_unit must not start or enable anything")

    monkeypatch.setattr("subprocess.run", fail)
    monkeypatch.setattr("subprocess.Popen", fail)
    install_unit(home=tmp_path, exec_path="/x/cgw")


class TestSettingsReadOnlyPath:
    def test_a_symlinked_settings_file_adds_its_real_directory(self, tmp_path):
        (tmp_path / ".claude").mkdir()
        real = tmp_path / "config-repo" / "settings.json"
        real.parent.mkdir()
        real.write_text("{}")
        (tmp_path / ".claude" / "settings.json").symlink_to(real)
        assert settings_read_only_paths(home=tmp_path) == [real.parent]

    def test_a_plain_settings_file_adds_nothing(self, tmp_path):
        (tmp_path / ".claude").mkdir()
        (tmp_path / ".claude" / "settings.json").write_text("{}")
        assert settings_read_only_paths(home=tmp_path) == []

    def test_the_real_directory_reaches_the_unit(self, tmp_path):
        (tmp_path / ".claude").mkdir()
        real = tmp_path / "config-repo" / "settings.json"
        real.parent.mkdir()
        real.write_text("{}")
        (tmp_path / ".claude" / "settings.json").symlink_to(real)
        written = install_unit(home=tmp_path, exec_path="/x/cgw")
        assert f"-{real.parent}" in written.read_text()


class TestQuoting:
    def test_a_path_with_a_space_is_quoted(self):
        text = unit_text(exec_path="/home/user/My Tools/cgw")
        assert 'ExecStart="/home/user/My Tools/cgw" watch' in text

    def test_a_percent_is_doubled_so_systemd_does_not_read_a_specifier(self):
        text = unit_text(exec_path="/opt/100%/cgw")
        assert "ExecStart=/opt/100%%/cgw watch" in text

    def test_the_db_path_is_quoted_too(self):
        text = unit_text(exec_path="/x/cgw", db_path="/var/my data/cgw.db")
        assert 'ExecStart=/x/cgw --db "/var/my data/cgw.db" watch' in text

    def test_our_own_specifiers_are_left_alone(self):
        assert "-%h/.claude.json" in unit_text(exec_path="/x/cgw")

    def test_extra_read_only_paths_keep_the_optional_prefix(self):
        text = unit_text(exec_path="/x/cgw", read_only_extra=["/home/user/Programming/conf"])
        assert "-/home/user/Programming/conf" in text
        line = text.partition("ReadOnlyPaths=")[2].split("\n")[0]
        assert all(entry.startswith("-") for entry in line.split())
