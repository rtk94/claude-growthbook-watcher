"""`cgw-statusline`: the status segment, cached so a status bar can call it on every redraw."""

import os
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta

import pytest

from claude_growthbook_watcher import statusline
from claude_growthbook_watcher.statusline import MAX_AGE, cache_path, main
from claude_growthbook_watcher.store import Store
from claude_growthbook_watcher.times import utc_iso


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A database with a live collector run, an empty cache home, colour on."""
    db = tmp_path / "cgw.db"
    Store(db).close()
    now = datetime.now(UTC)
    conn = sqlite3.connect(db)
    with conn:
        conn.execute(
            "INSERT INTO collector_runs (started_at, alive_at) VALUES (?, ?)",
            (utc_iso(now - timedelta(hours=1)), utc_iso(now - timedelta(seconds=10))),
        )
    conn.close()
    monkeypatch.setenv("CGW_DB", str(db))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("NO_COLOR", raising=False)
    return tmp_path


def _out(capsys) -> str:
    return capsys.readouterr().out


def _count_computes(monkeypatch) -> list[bool]:
    calls: list[bool] = []
    real = statusline.compute_line

    def counting(color: bool) -> str:
        calls.append(color)
        return real(color)

    monkeypatch.setattr(statusline, "compute_line", counting)
    return calls


def _age(path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then))


def test_prints_the_status_line_and_caches_it(env, capsys):
    assert main([]) == 0
    out = _out(capsys)
    assert out.startswith("cgw ") and "●" in out and out.count("\n") == 1
    assert cache_path(color=True).read_text() == out


def test_a_fresh_cache_is_printed_without_reading_the_database(env, capsys, monkeypatch):
    main([])
    _out(capsys)
    calls = _count_computes(monkeypatch)
    cache_path(color=True).write_text("cgw cached\n")
    assert main([]) == 0
    assert _out(capsys) == "cgw cached\n"
    assert calls == []


def test_a_stale_cache_is_refreshed(env, capsys, monkeypatch):
    cache = cache_path(color=True)
    cache.parent.mkdir(parents=True)
    cache.write_text("cgw old\n")
    _age(cache, MAX_AGE + 1)
    calls = _count_computes(monkeypatch)
    main([])
    assert calls == [True]
    assert "old" not in _out(capsys)


def test_a_cache_dated_in_the_future_is_refreshed(env, capsys, monkeypatch):
    # clock skew must not freeze the line until the clock catches up
    cache = cache_path(color=True)
    cache.parent.mkdir(parents=True)
    cache.write_text("cgw old\n")
    _age(cache, -3600)
    calls = _count_computes(monkeypatch)
    main([])
    assert calls == [True]


def test_an_empty_cache_is_refreshed(env, capsys, monkeypatch):
    cache = cache_path(color=True)
    cache.parent.mkdir(parents=True)
    cache.write_text("")
    calls = _count_computes(monkeypatch)
    main([])
    assert calls == [True]
    assert _out(capsys).startswith("cgw ")


def test_no_color_has_no_escapes_and_its_own_cache(env, capsys, monkeypatch):
    main([])
    _out(capsys)
    monkeypatch.setenv("NO_COLOR", "1")
    main([])
    plain = _out(capsys)
    assert "\x1b" not in plain
    assert cache_path(color=False) != cache_path(color=True)
    assert cache_path(color=False).read_text() == plain


def test_without_a_database_says_so_and_creates_none(tmp_path, capsys, monkeypatch):
    missing = tmp_path / "none.db"
    monkeypatch.setenv("CGW_DB", str(missing))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("NO_COLOR", "1")
    assert main([]) == 0
    assert _out(capsys) == "cgw ✗ no database\n"
    assert not missing.exists()


def test_an_unexpected_error_still_prints_a_red_line(env, capsys, monkeypatch):
    def boom(color: bool) -> str:
        raise ZeroDivisionError

    monkeypatch.setattr(statusline, "compute_line", boom)
    assert main([]) == 0
    assert _out(capsys) == "\x1b[31mcgw ✗ error\x1b[0m\n"


def test_an_unwritable_cache_still_prints_the_line(env, capsys):
    cache_dir = cache_path(color=True).parent
    cache_dir.mkdir(parents=True)
    cache_dir.chmod(0o500)
    try:
        assert main([]) == 0
        assert _out(capsys).startswith("cgw ")
    finally:
        cache_dir.chmod(0o700)


def test_leaves_no_temp_files_and_sweeps_a_dead_writers(env, capsys):
    cache_dir = cache_path(color=True).parent
    cache_dir.mkdir(parents=True)
    dead = subprocess.run(
        [sys.executable, "-c", "import os; print(os.getpid())"],
        capture_output=True,
        text=True,
        check=True,
    )
    orphan = cache_dir / f".statusline.tmp.{dead.stdout.strip()}.abcd1234"
    orphan.write_text("half")
    main([])
    assert sorted(p.name for p in cache_dir.iterdir()) == [cache_path(color=True).name]


def test_help_prints_usage_and_touches_nothing(env, capsys):
    assert main(["--help"]) == 0
    assert "status line" in _out(capsys)
    assert not cache_path(color=True).exists()


def test_the_fast_path_does_not_load_the_database_code():
    # The point of a separate command: a cache hit must not pay for importing the store.
    code = (
        "import sys, claude_growthbook_watcher.statusline as s;"
        "print(any(m.endswith(('.store', '.status', '.cli')) for m in sys.modules))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


def test_reader_busy_timeout_can_be_shortened(env):
    with Store(env / "cgw.db", read_only=True, busy_timeout_ms=500) as store:
        assert store.rows("PRAGMA busy_timeout")[0][0] == 500


def test_a_temp_file_with_an_impossible_pid_neither_crashes_nor_loses_the_line(env, capsys):
    # os.kill raises OverflowError for a pid this large; the line must still be printed
    cache_dir = cache_path(color=True).parent
    cache_dir.mkdir(parents=True)
    (cache_dir / ".statusline.tmp.99999999999999999999.ab").write_text("x")
    assert main([]) == 0
    assert _out(capsys).startswith("cgw ")


def test_the_line_is_printed_even_if_caching_fails_unexpectedly(env, capsys, monkeypatch):
    def boom(path, line):
        raise ZeroDivisionError

    monkeypatch.setattr(statusline, "_store", boom)
    assert main([]) == 0
    assert _out(capsys).startswith("cgw ")


def test_each_database_has_its_own_cache(env, capsys, monkeypatch):
    first = cache_path(color=True)
    monkeypatch.setenv("CGW_DB", str(env / "other.db"))
    assert cache_path(color=True) != first
    main([])
    assert _out(capsys).rstrip().endswith("no database\x1b[0m")
    monkeypatch.setenv("CGW_DB", str(env / "cgw.db"))
    main([])
    assert "●" in _out(capsys)


def test_cache_name_follows_the_same_database_path_as_cgw(env, monkeypatch):
    from claude_growthbook_watcher.paths import default_db_path
    from claude_growthbook_watcher.store import default_db_path as from_store

    assert default_db_path is from_store  # one definition, re-exported
    monkeypatch.delenv("CGW_DB")
    monkeypatch.setenv("XDG_DATA_HOME", str(env / "data"))
    assert default_db_path() == env / "data" / "claude-growthbook-watcher" / "cgw.db"


def test_a_closed_stdout_is_not_a_traceback(env):
    # e.g. the caller's `timeout` fired, or a pipe reader exited early
    proc = subprocess.Popen(
        [sys.executable, "-c", "from claude_growthbook_watcher.statusline import main; main([])"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    proc.stdout.close()
    _, err = proc.communicate(timeout=10)
    assert err == b""
    assert proc.returncode == 0
