"""Which Claude Code clients are running, from /proc/<pid>/exe (ADR 0004)."""

import os
from datetime import UTC, datetime

import pytest

from claude_growthbook_watcher.clients import (
    Client,
    ClientScan,
    classify_argv0,
    classify_exe,
    client_start_times,
    describe_clients,
    parse_clients,
    running_clients,
)


class TestClassifyExe:
    @pytest.mark.parametrize(
        ("path", "client"),
        [
            ("/home/user/.local/share/claude/versions/2.1.341", Client("cli", "2.1.341")),
            (
                "/home/user/.config/Claude/claude-code/2.1.341/bfcf0b208db6/claude",
                Client("desktop", "2.1.341"),
            ),
            (
                "/home/user/.vscode/extensions/anthropic.claude-code-2.1.208-linux-x64"
                "/resources/native-binary/claude",
                Client("vscode", "2.1.208"),
            ),
        ],
    )
    def test_each_client_is_recognised_with_its_version(self, path, client):
        assert classify_exe(path) == client

    def test_a_binary_deleted_by_an_update_still_counts(self):
        path = "/home/user/.config/Claude/claude-code/2.1.335/e72c0f72b1e3/claude (deleted)"
        assert classify_exe(path) == Client("desktop", "2.1.335")

    @pytest.mark.parametrize(
        "path",
        [
            "/usr/bin/python3.13",
            "/usr/lib/claude-desktop/claude-desktop",  # the Electron app itself, not Claude Code
            "/home/user/.local/share/claude/versions/not-a-version",
            "/home/user/.local/bin/cgw",
        ],
    )
    def test_anything_else_is_not_a_client(self, path):
        assert classify_exe(path) is None


class TestClassifyArgv0:
    """The fallback when /proc/<pid>/exe is not readable, as inside the service's sandbox."""

    def test_desktop_runs_its_binary_by_full_path(self):
        path = "/home/user/.config/Claude/claude-code/2.1.341/bfcf0b208db6/claude"
        assert classify_argv0(path) == Client("desktop", "2.1.341")

    def test_the_cli_is_started_as_bare_claude_so_its_version_is_unknown(self):
        assert classify_argv0("claude") == Client("cli", None)

    def test_the_cli_started_by_full_path_is_still_the_cli(self):
        assert classify_argv0("/home/user/.local/bin/claude") == Client("cli", None)

    @pytest.mark.parametrize("argv0", ["", "/usr/lib/claude-desktop/claude-desktop", "python3"])
    def test_anything_else_is_not_a_client(self, argv0):
        assert classify_argv0(argv0) is None


class TestRunningClients:
    @pytest.fixture
    def proc(self, tmp_path):
        """A fake /proc: numbered directories whose `exe` links point at fake binaries."""

        def add(name: str, target: str) -> None:
            (tmp_path / name).mkdir()
            (tmp_path / name / "exe").symlink_to(target)

        add("100", "/home/user/.local/share/claude/versions/2.1.341")
        add("101", "/home/user/.local/share/claude/versions/2.1.341")
        add("200", "/home/user/.config/Claude/claude-code/2.1.341/abc/claude")
        add("300", "/usr/bin/bash")
        (tmp_path / "self").mkdir()  # not a pid
        (tmp_path / "400").mkdir()  # a process with no readable exe (kernel thread, other user)
        return tmp_path

    def test_lists_every_client_process(self, proc):
        assert sorted(running_clients(proc).clients) == [
            Client("cli", "2.1.341"),
            Client("cli", "2.1.341"),
            Client("desktop", "2.1.341"),
        ]

    def test_an_unreadable_exe_falls_back_to_the_command_line(self, tmp_path):
        for pid, argv0 in (("500", "claude"), ("501", "/x/Claude/claude-code/2.1.341/h/claude")):
            (tmp_path / pid).mkdir()
            (tmp_path / pid / "exe").write_text("")  # readlink fails on a non-link
            (tmp_path / pid / "cmdline").write_bytes(argv0.encode() + b"\0--flag\0")
        assert sorted(running_clients(tmp_path).clients) == [
            Client("cli", None),
            Client("desktop", "2.1.341"),
        ]

    def test_another_users_processes_are_ignored(self, tmp_path):
        (tmp_path / "700").mkdir()
        (tmp_path / "700" / "exe").write_text("")
        (tmp_path / "700" / "cmdline").write_bytes(b"claude\0")
        assert running_clients(tmp_path, uid=os.getuid() + 1) == ClientScan([])
        assert running_clients(tmp_path).clients == [Client("cli", None)]

    def test_a_process_that_cannot_be_read_at_all_is_counted(self, tmp_path):
        locked = tmp_path / "600"
        locked.mkdir()
        (locked / "exe").symlink_to("/home/user/.local/share/claude/versions/2.1.341")
        locked.chmod(0)
        try:
            scan = running_clients(tmp_path)
        finally:
            locked.chmod(0o755)
        assert scan == ClientScan(clients=[], unreadable=1)

    def test_a_missing_proc_means_unknown(self, tmp_path):
        assert running_clients(tmp_path / "nope") == ClientScan(clients=[], error="no /proc")


class TestDescribeClients:
    def test_known_and_unknown_versions_of_one_client_sort_together(self):
        scan = ClientScan([Client("cli", "2.1.341"), Client("cli", None)])
        assert describe_clients(scan) == "clients: cli ?, cli 2.1.341"

    def test_counts_and_orders_clients(self):
        clients = [Client("desktop", "2.1.341"), Client("cli", "2.1.341"), Client("cli", "2.1.341")]
        assert describe_clients(ClientScan(clients)) == "clients: cli 2.1.341 x2, desktop 2.1.341"

    def test_an_unknown_version_is_a_question_mark(self):
        assert describe_clients(ClientScan([Client("cli", None)])) == "clients: cli ?"

    def test_says_so_when_none_are_running(self):
        assert describe_clients(ClientScan([])) == "clients: none running"

    def test_none_found_with_unreadable_processes_is_unknown_not_none(self):
        scan = ClientScan([], unreadable=3)
        assert describe_clients(scan) == "clients: unknown (3 processes unreadable)"

    def test_one_unreadable_process_is_singular(self):
        assert describe_clients(ClientScan([], unreadable=1)) == (
            "clients: unknown (1 process unreadable)"
        )

    def test_a_failed_scan_says_why(self):
        assert describe_clients(ClientScan([], error="no /proc")) == "clients: unknown (no /proc)"

    def test_clients_found_despite_unreadable_processes_are_listed(self):
        scan = ClientScan([Client("cli", "2.1.341")], unreadable=3)
        assert describe_clients(scan) == "clients: cli 2.1.341 (3 processes unreadable)"


class TestParseClients:
    """The inverse of ``describe_clients``, read back from a stored event detail (ADR 0006)."""

    @pytest.mark.parametrize(
        "scan",
        [
            ClientScan([Client("cli", "2.1.341")]),
            ClientScan([Client("cli", "2.1.341"), Client("cli", "2.1.341")]),
            ClientScan([Client("desktop", "2.1.341"), Client("cli", "2.1.345")]),
            ClientScan([Client("cli", None), Client("desktop", "2.1.341")]),
            ClientScan([Client("cli", "2.1.341"), Client("vscode", "2.1.208")]),
            ClientScan([Client("cli", "2.1.341")], unreadable=3),
        ],
    )
    def test_round_trips_describe_clients(self, scan):
        parsed = parse_clients(describe_clients(scan))
        assert parsed is not None
        assert sorted(parsed) == sorted(set(scan.clients))

    def test_a_count_is_not_repeated(self):
        assert parse_clients("clients: cli 2.1.341 x2, desktop 2.1.341") == (
            Client("cli", "2.1.341"),
            Client("desktop", "2.1.341"),
        )

    def test_a_question_mark_is_an_unknown_version(self):
        assert parse_clients("clients: cli ?, desktop 2.1.341") == (
            Client("cli", None),
            Client("desktop", "2.1.341"),
        )

    def test_reads_the_segment_after_other_detail(self):
        detail = "fetched_at moved forward; clients: cli ?, desktop 2.1.341"
        assert parse_clients(detail) == (Client("cli", None), Client("desktop", "2.1.341"))

    @pytest.mark.parametrize(
        "detail",
        [
            None,
            "",
            "fetched_at moved forward",
            "clients: unknown (no /proc)",
            "clients: unknown (3 processes unreadable)",
            "clients: none running",
            "something; clients: none running",
        ],
    )
    def test_no_usable_segment_is_none(self, detail):
        assert parse_clients(detail) is None


BOOT = 1_765_000_000  # /proc/stat btime, epoch seconds


def fake_stat(pid: str, start_ticks: int) -> str:
    """/proc/<pid>/stat: the command name may hold spaces and parentheses, starttime is field 22."""
    rest = ["S"] + ["0"] * 18 + [str(start_ticks)] + ["0"] * 10
    return f"{pid} (claude (x) y) " + " ".join(rest)


class TestClientStartTimes:
    @pytest.fixture
    def proc(self, tmp_path):
        (tmp_path / "stat").write_text(f"cpu 1 2 3\nbtime {BOOT}\nprocesses 9\n")

        def add(pid: str, target: str, ticks: int) -> None:
            (tmp_path / pid).mkdir()
            (tmp_path / pid / "exe").symlink_to(target)
            (tmp_path / pid / "stat").write_text(fake_stat(pid, ticks))

        add("100", "/home/user/.local/share/claude/versions/2.1.341", 8000)
        add("200", "/home/user/.config/Claude/claude-code/2.1.341/abc/claude", 500)
        add("300", "/usr/bin/bash", 100)
        return tmp_path

    def test_every_client_process_start_time(self, proc):
        assert sorted(client_start_times(proc, hz=100)) == [
            datetime.fromtimestamp(BOOT + 5, UTC),
            datetime.fromtimestamp(BOOT + 80, UTC),
        ]

    def test_a_process_without_a_readable_stat_is_skipped(self, proc):
        (proc / "100" / "stat").unlink()
        assert client_start_times(proc, hz=100) == [datetime.fromtimestamp(BOOT + 5, UTC)]

    def test_no_boot_time_means_no_start_times(self, proc):
        (proc / "stat").write_text("cpu 1 2 3\n")
        assert client_start_times(proc, hz=100) == []

    def test_a_missing_proc_means_no_start_times(self, tmp_path):
        assert client_start_times(tmp_path / "nope", hz=100) == []
