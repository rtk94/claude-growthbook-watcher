"""Stage C units: `cgw-ingest` and `cgw-backup`, each a oneshot service plus a timer."""

import re
import shutil
import subprocess

import pytest

from claude_growthbook_watcher.cli import main
from claude_growthbook_watcher.unit import MARKER, UnitExists, install_unit

# ADR reading: `install_unit` keeps returning the path of cgw.service and now also writes
# cgw-ingest.service, cgw-ingest.timer, cgw-backup.service and cgw-backup.timer beside it, with the
# same marker, atomic-write and --force rules. The ingest timer uses OnCalendar (every 15 minutes)
# or OnUnitActiveSec=15min; Persistent=true only has an effect with OnCalendar, which is the
# reading most consistent with the ADR's pairing of the two. The backup timer is daily.
# ADR reading: the backup service's destination is `<home>/.local/share/claude-growthbook-watcher/
# backups`, written as `%h/...` or as the absolute path of the given home.

NEW = (
    "cgw-ingest.service",
    "cgw-ingest.timer",
    "cgw-backup.service",
    "cgw-backup.timer",
)
ALL = ("cgw.service", *NEW)


@pytest.fixture(autouse=True)
def _no_xdg(monkeypatch):
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)


def unit_dir(home):
    return home / ".config" / "systemd" / "user"


def installed(home, **kw):
    install_unit(home=home, exec_path=kw.pop("exec_path", "/x/cgw"), **kw)
    return {name: (unit_dir(home) / name).read_text() for name in ALL}


def line(text, key):
    match = re.search(rf"^{key}=(.*)$", text, re.MULTILINE)
    assert match, f"no {key}= in:\n{text}"
    return match.group(1)


def test_all_five_units_are_written_and_only_those(tmp_path):
    install_unit(home=tmp_path, exec_path="/x/cgw")
    assert sorted(p.name for p in unit_dir(tmp_path).iterdir()) == sorted(ALL)


def test_the_return_value_is_still_the_watch_service(tmp_path):
    written = install_unit(home=tmp_path, exec_path="/x/cgw")
    assert written == unit_dir(tmp_path) / "cgw.service"


def test_every_unit_starts_with_the_marker(tmp_path):
    for name, text in installed(tmp_path).items():
        assert text.startswith(MARKER), name


def test_the_ingest_service_is_a_oneshot_running_cgw_ingest(tmp_path):
    text = installed(tmp_path)["cgw-ingest.service"]
    assert line(text, "Type") == "oneshot"
    assert line(text, "ExecStart") == "/x/cgw ingest"
    assert "Restart=always" not in text


def test_the_backup_service_is_a_oneshot_writing_to_the_default_directory(tmp_path):
    text = installed(tmp_path)["cgw-backup.service"]
    assert line(text, "Type") == "oneshot"
    exec_line = line(text, "ExecStart")
    assert exec_line.startswith("/x/cgw backup ")
    destination = exec_line.removeprefix("/x/cgw backup ").split()[0].strip('"')
    assert destination in (
        "%h/.local/share/claude-growthbook-watcher/backups",
        f"{tmp_path}/.local/share/claude-growthbook-watcher/backups",
    )


def test_the_oneshot_services_carry_the_same_read_only_paths_as_the_watcher(tmp_path):
    units = installed(tmp_path)
    wanted = line(units["cgw.service"], "ReadOnlyPaths")
    assert line(units["cgw-ingest.service"], "ReadOnlyPaths") == wanted
    assert line(units["cgw-backup.service"], "ReadOnlyPaths") == wanted


def test_the_real_settings_directory_reaches_the_oneshot_services(tmp_path):
    (tmp_path / ".claude").mkdir()
    real = tmp_path / "config-repo" / "settings.json"
    real.parent.mkdir()
    real.write_text("{}")
    (tmp_path / ".claude" / "settings.json").symlink_to(real)
    units = installed(tmp_path)
    for name in ("cgw-ingest.service", "cgw-backup.service"):
        assert f"-{real.parent}" in units[name]


def test_the_effective_db_is_passed_to_both_services(tmp_path):
    units = installed(tmp_path, db_path="/var/lib/cgw.db")
    assert line(units["cgw-ingest.service"], "ExecStart") == "/x/cgw --db /var/lib/cgw.db ingest"
    assert line(units["cgw-backup.service"], "ExecStart").startswith(
        "/x/cgw --db /var/lib/cgw.db backup "
    )


def test_a_path_with_a_space_or_percent_is_quoted_in_the_new_services(tmp_path):
    units = installed(tmp_path, exec_path="/opt/My Tools/100%/cgw", db_path="/d b/cgw.db")
    for name in ("cgw-ingest.service", "cgw-backup.service"):
        assert line(units[name], "ExecStart").startswith('"/opt/My Tools/100%%/cgw" --db "/d b/')


def test_the_services_are_not_installed_themselves_the_timers_are(tmp_path):
    units = installed(tmp_path)
    assert "WantedBy=timers.target" in units["cgw-ingest.timer"]
    assert "WantedBy=timers.target" in units["cgw-backup.timer"]
    assert "[Install]" not in units["cgw-ingest.service"]
    assert "[Install]" not in units["cgw-backup.service"]


def test_the_ingest_timer_fires_every_fifteen_minutes_and_catches_up(tmp_path):
    text = installed(tmp_path)["cgw-ingest.timer"]
    assert line(text, "Persistent") == "true"
    calendar = re.search(r"^OnCalendar=(.*)$", text, re.MULTILINE)
    interval = re.search(r"^OnUnitActiveSec=(.*)$", text, re.MULTILINE)
    assert calendar or interval
    if calendar:
        assert re.search(r"/15\b|0,15,30,45|00,15,30,45", calendar.group(1)), calendar.group(1)
    else:
        assert interval.group(1) in ("15min", "15m", "900", "900s")


def test_the_backup_timer_is_daily_and_catches_up(tmp_path):
    text = installed(tmp_path)["cgw-backup.timer"]
    assert line(text, "Persistent") == "true"
    calendar = re.search(r"^OnCalendar=(.*)$", text, re.MULTILINE)
    interval = re.search(r"^OnUnitActiveSec=(.*)$", text, re.MULTILINE)
    assert calendar or interval
    if calendar:
        assert re.fullmatch(r"daily|\*-\*-\* [\d:]+", calendar.group(1).strip()), calendar.group(1)
    else:
        assert interval.group(1) in ("1d", "24h", "86400")


def test_reinstalling_is_idempotent(tmp_path):
    first = installed(tmp_path)
    assert installed(tmp_path) == first
    assert sorted(p.name for p in unit_dir(tmp_path).iterdir()) == sorted(ALL)


def test_units_we_wrote_are_replaced_without_force(tmp_path):
    installed(tmp_path, exec_path="/old/cgw")
    units = installed(tmp_path, exec_path="/new/cgw")
    for name in ("cgw.service", "cgw-ingest.service", "cgw-backup.service"):
        assert "/new/cgw" in units[name] and "/old/cgw" not in units[name], name


@pytest.mark.parametrize("name", NEW)
def test_a_foreign_unit_is_never_touched_without_force(tmp_path, name):
    install_unit(home=tmp_path, exec_path="/x/cgw")
    path = unit_dir(tmp_path) / name
    path.write_text("# hand-rolled\n[Unit]\nDescription=mine\n")
    with pytest.raises(UnitExists) as exc:
        install_unit(home=tmp_path, exec_path="/y/cgw")
    assert name in str(exc.value)
    assert path.read_text() == "# hand-rolled\n[Unit]\nDescription=mine\n"


@pytest.mark.parametrize("name", NEW)
def test_force_replaces_a_foreign_unit(tmp_path, name):
    install_unit(home=tmp_path, exec_path="/x/cgw")
    path = unit_dir(tmp_path) / name
    path.write_text("# mine\n")
    install_unit(home=tmp_path, exec_path="/x/cgw", force=True)
    assert path.read_text().startswith(MARKER)


def test_a_refusal_leaves_no_temporary_files(tmp_path):
    install_unit(home=tmp_path, exec_path="/x/cgw")
    (unit_dir(tmp_path) / "cgw-backup.timer").write_text("# mine\n")
    with pytest.raises(UnitExists):
        install_unit(home=tmp_path, exec_path="/y/cgw")
    assert not [p for p in unit_dir(tmp_path).iterdir() if p.name.endswith(".tmp")]


def test_installing_runs_no_subprocess(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("install_unit must not start or enable anything")

    monkeypatch.setattr("subprocess.run", fail)
    monkeypatch.setattr("subprocess.Popen", fail)
    install_unit(home=tmp_path, exec_path="/x/cgw")


@pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="systemd-analyze not installed")
def test_systemd_analyze_verify_is_clean(tmp_path):
    install_unit(home=tmp_path, exec_path="/usr/bin/true")
    paths = [str(unit_dir(tmp_path) / name) for name in ALL]
    result = subprocess.run(
        ["systemd-analyze", "--user", "verify", *paths],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr.strip() == "", result.stderr


class TestCli:
    @pytest.fixture
    def home(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        (home / ".claude").mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("CGW_DB", str(tmp_path / "cgw.db"))
        return home

    def test_the_command_writes_all_five_and_lists_the_timers_to_enable(
        self, home, capsys, monkeypatch
    ):
        monkeypatch.setattr("subprocess.run", lambda *a, **k: pytest.fail("ran systemctl"))
        assert main(["install-unit"]) == 0
        out = capsys.readouterr().out
        assert sorted(p.name for p in unit_dir(home).iterdir()) == sorted(ALL)
        assert "systemctl --user enable --now cgw" in out
        assert "cgw-ingest.timer" in out and "cgw-backup.timer" in out
        assert "daemon-reload" in out

    def test_the_effective_database_reaches_the_new_units(self, home, tmp_path):
        main(["install-unit"])
        for name in ("cgw-ingest.service", "cgw-backup.service"):
            assert f"--db {tmp_path / 'cgw.db'} " in (unit_dir(home) / name).read_text()

    def test_a_foreign_timer_refuses_the_command_and_names_force(self, home, capsys):
        main(["install-unit"])
        (unit_dir(home) / "cgw-ingest.timer").write_text("# mine\n")
        capsys.readouterr()
        assert main(["install-unit"]) == 1
        assert "--force" in capsys.readouterr().err
        assert (unit_dir(home) / "cgw-ingest.timer").read_text() == "# mine\n"
        assert main(["install-unit", "--force"]) == 0


def test_every_unit_is_checked_before_any_is_written(tmp_path):
    install_unit(home=tmp_path, exec_path="/old/cgw")
    main = unit_dir(tmp_path) / "cgw.service"
    (unit_dir(tmp_path) / "cgw-backup.timer").write_text("# mine\n")
    before = main.read_bytes()
    with pytest.raises(UnitExists):
        install_unit(home=tmp_path, exec_path="/new/cgw")
    assert main.read_bytes() == before and b"/old/cgw" in before


def test_the_cli_refuses_without_touching_the_watcher_unit(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CGW_DB", str(tmp_path / "cgw.db"))
    assert main(["install-unit"]) == 0
    watcher = unit_dir(home) / "cgw.service"
    watcher.write_text(watcher.read_text().replace("watch", "watch --debounce 9"))
    (unit_dir(home) / "cgw-backup.timer").write_text("# mine\n")
    before = watcher.read_bytes()
    capsys.readouterr()
    assert main(["install-unit"]) == 1
    assert watcher.read_bytes() == before


def test_a_write_error_is_a_sentence_and_leaves_no_temporary_file(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CGW_DB", str(tmp_path / "cgw.db"))

    def broken(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("claude_growthbook_watcher.unit.os.replace", broken)
    assert main(["install-unit"]) == 1
    err = capsys.readouterr().err
    assert "No space left" in err and "Traceback" not in err
    directory = unit_dir(home)
    assert not directory.exists() or not [p for p in directory.iterdir() if p.name.endswith(".tmp")]


def test_the_oneshots_have_a_start_timeout(tmp_path):
    units = installed(tmp_path)
    assert line(units["cgw-ingest.service"], "TimeoutStartSec") == "30min"
    assert line(units["cgw-backup.service"], "TimeoutStartSec") == "15min"


def test_ingest_keeps_normal_io_priority_so_it_cannot_starve_the_watcher(tmp_path):
    units = installed(tmp_path)
    assert "IOSchedulingClass" not in units["cgw-ingest.service"]
    assert line(units["cgw-ingest.service"], "Nice") == "10"
