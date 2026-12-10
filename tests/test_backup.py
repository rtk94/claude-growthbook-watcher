"""`cgw backup DIR [--keep N] [--scrub]`: a consistent, verified, gzipped copy of the database."""

import gzip
import os
import re
import sqlite3
import threading
import time

import pytest
from synthetic import api_request, assistant, user, write_transcript

from claude_growthbook_watcher.cli import main
from claude_growthbook_watcher.sqlite_setup import connect_writer, write

# ADR reading: the file is `cgw-<UTC %Y%m%dT%H%M%SZ>.db.gz` in DIR (created if absent), mode 0600,
# and the command prints its path on stdout. `--keep N` (default 7, N >= 0 as a whole number)
# prunes after a successful write and counts only files matching `cgw-*.db.gz`; "newest" is by
# the timestamp in the name, which the tests keep consistent with mtime. `--scrub` replaces
# identifying text with NULL or a stable pseudonym that carries no part of the original; counts
# and ids (session ids, request ids, hashes, tokens) are kept. A missing source, a failed
# integrity check or any other failure prints a sentence on stderr, exits 1 and writes nothing.
# ADR reading: `--db` works after the subcommand as for the other commands.

NAME = re.compile(r"cgw-(?:scrubbed-)?\d{8}T\d{6}Z\.db\.gz")
REAL = re.compile(r"cgw-\d{8}T\d{6}Z\.db\.gz")
SCRUBBED = re.compile(r"cgw-scrubbed-\d{8}T\d{6}Z\.db\.gz")
PLANTED = "detail at " + "/home/" + "someone/" + "secretproj"  # built at runtime: leak-scan safe
PROJECT = "-home-user-secretproj"


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    db = tmp_path / "data" / "cgw.db"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CGW_DB", str(db))
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    return home, db


@pytest.fixture
def populated(env):
    home, db = env
    root = home / ".claude"
    for sid in ("sess-a", "sess-b"):
        write_transcript(
            root,
            sid,
            assistant(msg=f"{sid}-1", session=sid),
            assistant(msg=f"{sid}-2", session=sid, ts="2026-12-10T10:00:05.000Z"),
            user("hi", session=sid, ts="2026-12-10T10:00:06.000Z", uuid=f"{sid}-p"),
            api_request(ref=f"{sid}-r", session=sid),
            project=PROJECT + sid[-1],
        )
    assert main(["ingest"]) == 0
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO events (ts, source, key, old_json, new_json, attribution)"
        " VALUES ('2026-12-10T09:00:00.000000+00:00', 'flags', 'flags.a', 'false', 'true',"
        " 'server')"
    )
    conn.execute("UPDATE events SET detail = ?", (PLANTED,))
    conn.commit()
    conn.close()
    return home, db


@pytest.fixture
def out(tmp_path):
    return tmp_path / "backups"


def backups(directory):
    return sorted(p for p in directory.iterdir() if NAME.fullmatch(p.name))


def real(directory):
    return sorted(p.name for p in directory.iterdir() if REAL.fullmatch(p.name))


def scrubbed_files(directory):
    return sorted(p.name for p in directory.iterdir() if SCRUBBED.fullmatch(p.name))


def restore(path, to):
    to.write_bytes(gzip.decompress(path.read_bytes()))
    return to


def table_counts(db):
    conn = sqlite3.connect(db)
    try:
        tables = [
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if not r[0].startswith("sqlite_")
        ]
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
    finally:
        conn.close()


def real_backup(directory):
    (name,) = real(directory)
    return directory / name


def run(capsys, *args):
    capsys.readouterr()
    rc = main(["backup", *map(str, args)])
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


class TestSnapshot:
    def test_writes_one_gzipped_timestamped_file(self, populated, out, capsys):
        rc, stdout, _ = run(capsys, out)
        assert rc == 0
        (file,) = backups(out)
        assert str(file) in stdout
        assert gzip.decompress(file.read_bytes()).startswith(b"SQLite format 3")

    def test_the_restored_copy_has_every_row_and_passes_integrity_check(
        self, populated, out, tmp_path, capsys
    ):
        _, db = populated
        run(capsys, out)
        copy = restore(backups(out)[0], tmp_path / "restored.db")
        conn = sqlite3.connect(copy)
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        conn.close()
        assert table_counts(copy) == table_counts(db)
        assert table_counts(copy)["request_configs"] == 2

    def test_the_restored_copy_opens_with_report_and_sessions(
        self, populated, out, tmp_path, capsys
    ):
        run(capsys, out)
        copy = restore(backups(out)[0], tmp_path / "restored.db")
        capsys.readouterr()
        assert main(["report", "--db", str(copy)]) == 0
        assert "flags.a" in capsys.readouterr().out
        assert main(["sessions", "--db", str(copy), "-v"]) == 0
        assert PROJECT + "a" in capsys.readouterr().out

    def test_the_file_is_owner_only_even_under_a_permissive_umask(self, populated, out, capsys):
        old = os.umask(0)
        try:
            run(capsys, out)
        finally:
            os.umask(old)
        assert backups(out)[0].stat().st_mode & 0o777 == 0o600

    def test_nothing_but_the_backup_is_left_in_the_directory(self, populated, out, capsys):
        run(capsys, out)
        assert [p.name for p in out.iterdir()] == [backups(out)[0].name]

    def test_the_destination_is_created_when_missing(self, populated, tmp_path, capsys):
        nested = tmp_path / "a" / "b" / "c"
        assert run(capsys, nested)[0] == 0
        assert len(backups(nested)) == 1

    def test_db_option_after_the_subcommand_selects_the_source(
        self, populated, out, tmp_path, capsys
    ):
        _, db = populated
        other = tmp_path / "other.db"
        other.write_bytes(db.read_bytes())
        assert run(capsys, out, "--db", other)[0] == 0
        assert len(backups(out)) == 1


class TestLiveSource:
    def test_a_copy_taken_while_another_connection_writes_is_consistent(
        self, populated, out, tmp_path, capsys
    ):
        _, db = populated
        stop = threading.Event()
        written = []

        def writer():
            conn = connect_writer(db)  # its own connection, as `cgw watch` would have
            try:
                while not stop.is_set():
                    with write(conn):
                        for _ in range(20):
                            conn.execute(
                                "INSERT INTO events (ts, source, key, attribution)"
                                " VALUES ('2026-12-10T09:30:00.000000+00:00', 'flags', 'k',"
                                " 'server')"
                            )
                    written.append(1)
            finally:
                conn.close()

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            while not written:
                time.sleep(0.005)
            results = [run(capsys, out) for _ in range(3)]
            time.sleep(1.1)  # distinct names for the next ones: the timestamp has second grain
        finally:
            stop.set()
            thread.join(10)
        assert all(rc == 0 for rc, _, _ in results)
        assert len(backups(out)) >= 1
        for i, file in enumerate(backups(out)):
            copy = restore(file, tmp_path / f"copy{i}.db")
            conn = sqlite3.connect(copy)
            assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            assert (events - 1) % 20 == 0  # no transaction is half in the snapshot
            conn.close()

    def test_the_source_is_not_modified(self, populated, out, capsys):
        _, db = populated
        before = (db.read_bytes(), db.stat().st_mtime_ns)
        run(capsys, out)
        run(capsys, out, "--scrub")
        assert (db.read_bytes(), db.stat().st_mtime_ns) == before

    def test_a_read_only_source_file_can_still_be_backed_up(self, populated, out, capsys):
        _, db = populated
        db.chmod(0o444)
        try:
            assert run(capsys, out)[0] == 0
        finally:
            db.chmod(0o644)


class TestFailures:
    def test_a_missing_source_is_a_sentence_and_creates_nothing(self, env, out, capsys):
        _, db = env
        rc, stdout, err = run(capsys, out)
        assert rc == 1 and stdout == ""
        assert str(db) in err and "Traceback" not in err
        assert not db.exists() and not db.parent.exists()
        assert not out.exists() or list(out.iterdir()) == []

    def test_a_source_that_is_not_a_database_writes_nothing(self, env, out, capsys):
        _, db = env
        db.parent.mkdir(parents=True)
        db.write_bytes(b"this is not a sqlite database" * 100)
        rc, _, err = run(capsys, out)
        assert rc == 1 and err.strip() and "Traceback" not in err
        assert not out.exists() or list(out.iterdir()) == []

    def test_a_database_failing_integrity_check_writes_nothing(self, env, out, capsys):
        _, db = env
        db.parent.mkdir(parents=True)
        conn = sqlite3.connect(db)
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO meta VALUES ('schema_version', '4')")
        conn.execute("CREATE TABLE t (a TEXT, b TEXT)")
        conn.execute("CREATE INDEX t_a ON t (a)")
        conn.executemany(
            "INSERT INTO t VALUES (?, ?)", [(f"v{i:05d}", "x" * 50) for i in range(500)]
        )
        conn.commit()
        root = conn.execute("SELECT rootpage FROM sqlite_master WHERE name='t_a'").fetchone()[0]
        size = conn.execute("PRAGMA page_size").fetchone()[0]
        conn.close()
        with open(db, "r+b") as f:  # wreck the index's root page: valid file, bad structure
            f.seek((root - 1) * size + 8)
            f.write(b"\xff" * 64)
        probe = sqlite3.connect(db)
        try:
            assert probe.execute("PRAGMA integrity_check").fetchone() != ("ok",)
        finally:
            probe.close()
        rc, _, err = run(capsys, out)
        assert rc == 1 and "integrity" in err.lower()
        assert not out.exists() or list(out.iterdir()) == []

    def test_a_negative_keep_is_refused(self, populated, out, capsys):
        with pytest.raises(SystemExit) as exc:
            main(["backup", str(out), "--keep", "-1"])
        assert exc.value.code == 2
        assert not out.exists()

    def test_the_directory_argument_is_required(self):
        with pytest.raises(SystemExit):
            main(["backup"])


def seed_old(directory, count):
    """`count` old backups, timestamps in the past, mtimes in the same order."""
    directory.mkdir(parents=True, exist_ok=True)
    names = []
    for day in range(1, count + 1):
        name = f"cgw-202601{day:02d}T000000Z.db.gz"
        path = directory / name
        path.write_bytes(gzip.compress(b"old"))
        stamp = time.mktime((2026, 1, day, 0, 0, 0, 0, 0, 0))
        os.utime(path, (stamp, stamp))
        names.append(name)
    return names


class TestRotation:
    def test_keeps_exactly_the_newest_n_including_the_new_one(self, populated, out, capsys):
        old = seed_old(out, 6)
        assert run(capsys, out, "--keep", "3")[0] == 0
        kept = [p.name for p in backups(out)]
        assert len(kept) == 3
        assert kept[:2] == old[-2:]  # the two newest old ones
        assert kept[2] not in old  # and the one just written

    def test_the_default_keeps_seven(self, populated, out, capsys):
        seed_old(out, 12)
        run(capsys, out)
        assert len(backups(out)) == 7

    def test_fewer_than_n_files_are_all_kept(self, populated, out, capsys):
        seed_old(out, 2)
        run(capsys, out, "--keep", "10")
        assert len(backups(out)) == 3

    def test_files_that_do_not_match_are_never_touched(self, populated, out, capsys):
        seed_old(out, 5)
        others = {
            "notes.txt": b"keep me",
            "cgw-latest.db": b"plain db name",
            "cgw-20260101T000000Z.db": b"not gzipped name",
            "cgw-20260101T000000Z.db.gz.bak": b"suffix after the name",
            "old-cgw-20260101T000000Z.db.gz": b"prefix before the name",
            "other-20260101T000000Z.db.gz": b"other prefix",
            "cgw.db.gz": b"no stamp",
            ".hidden": b"dot",
        }
        for name, data in others.items():
            (out / name).write_bytes(data)
        (out / "cgw-sub.db.gz").mkdir()
        run(capsys, out, "--keep", "1")
        for name, data in others.items():
            assert (out / name).read_bytes() == data, name
        assert (out / "cgw-sub.db.gz").is_dir()
        assert len(backups(out)) == 1

    def test_a_failed_backup_prunes_nothing(self, env, out, capsys):
        old = seed_old(out, 4)
        rc, _, _ = run(capsys, out, "--keep", "1")  # no source database
        assert rc == 1
        assert [p.name for p in backups(out)] == old

    def test_keep_zero_is_accepted_or_refused_but_never_deletes_the_new_backup_silently(
        self, populated, out, capsys
    ):
        """ADR leaves 0 open; whichever is chosen, rc 0 must mean a file exists."""
        try:
            rc = main(["backup", str(out), "--keep", "0"])
        except SystemExit:
            return
        if rc == 0:
            assert backups(out)


class TestScrub:
    def scrubbed(self, populated, out, tmp_path, capsys):
        run(capsys, out, "--scrub")
        return restore(backups(out)[0], tmp_path / "scrubbed.db")

    def test_no_project_name_or_path_survives(self, populated, out, tmp_path, capsys):
        home, _ = populated
        copy = self.scrubbed(populated, out, tmp_path, capsys)
        conn = sqlite3.connect(copy)
        dump = "\n".join(conn.iterdump())
        conn.close()
        raw = copy.read_bytes()
        for leaked in (PROJECT, str(home), "/home/", "secretproj", ".jsonl"):
            assert leaked not in dump, leaked
            assert leaked.encode() not in raw, leaked

    def test_every_count_and_id_is_kept(self, populated, out, tmp_path, capsys):
        _, db = populated
        copy = self.scrubbed(populated, out, tmp_path, capsys)
        assert table_counts(copy) == table_counts(db)
        for sql in (
            "SELECT session_id FROM sessions ORDER BY 1",
            "SELECT message_id, input_tokens, output_tokens FROM requests ORDER BY 1",
            "SELECT request_ref, config_hash, betas_json FROM request_configs ORDER BY 1",
            "SELECT uuid, kind FROM marks ORDER BY 1",
            "SELECT id, key, old_json, new_json FROM events ORDER BY 1",
            "SELECT offset, size FROM transcript_files ORDER BY offset, size",
        ):
            a, b = sqlite3.connect(db), sqlite3.connect(copy)
            assert a.execute(sql).fetchall() == b.execute(sql).fetchall(), sql
            a.close()
            b.close()

    def test_transcript_file_rows_stay_distinct(self, populated, out, tmp_path, capsys):
        copy = self.scrubbed(populated, out, tmp_path, capsys)
        conn = sqlite3.connect(copy)
        paths = [r[0] for r in conn.execute("SELECT path FROM transcript_files")]
        conn.close()
        assert len(paths) == 2 == len(set(paths))

    def test_the_scrubbed_copy_still_opens_with_sessions(self, populated, out, tmp_path, capsys):
        copy = self.scrubbed(populated, out, tmp_path, capsys)
        capsys.readouterr()
        assert main(["sessions", "--db", str(copy)]) == 0

    def test_event_details_are_nulled_in_the_copy_and_kept_in_a_plain_backup(
        self, populated, out, tmp_path, capsys
    ):
        copy = self.scrubbed(populated, out, tmp_path, capsys)
        conn = sqlite3.connect(copy)
        assert conn.execute("SELECT COUNT(*) FROM events WHERE detail IS NOT NULL").fetchone() == (
            0,
        )
        assert PLANTED.encode() not in copy.read_bytes()
        conn.close()
        run(capsys, out)
        plain = restore(real_backup(out), tmp_path / "plain.db")
        conn = sqlite3.connect(plain)
        assert conn.execute("SELECT detail FROM events").fetchone() == (PLANTED,)
        conn.close()

    def test_an_unscrubbed_backup_keeps_the_names(self, populated, out, tmp_path, capsys):
        run(capsys, out)
        copy = restore(backups(out)[0], tmp_path / "plain.db")
        conn = sqlite3.connect(copy)
        assert conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE project LIKE ?", (PROJECT + "%",)
        ).fetchone() == (2,)
        conn.close()

    def test_the_source_keeps_its_names_after_a_scrubbed_backup(self, populated, out, capsys):
        _, db = populated
        run(capsys, out, "--scrub")
        conn = sqlite3.connect(db)
        assert conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE project IS NOT NULL"
        ).fetchone() == (2,)
        conn.close()

    def test_every_text_column_is_free_of_paths_in_a_scrubbed_copy(
        self, populated, out, tmp_path, capsys
    ):
        """Whatever new column the schema grows, a path-shaped value must not survive."""
        copy = self.scrubbed(populated, out, tmp_path, capsys)
        conn = sqlite3.connect(copy)
        for (table,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall():
            for row in conn.execute(f"SELECT * FROM {table}"):
                for value in row:
                    if isinstance(value, str):
                        assert not value.startswith("/"), (table, value)
                        assert "-home-" not in value, (table, value)
        conn.close()


class TestScrubbedNaming:
    def test_a_scrubbed_backup_is_named_scrubbed(self, populated, out, capsys):
        run(capsys, out, "--scrub")
        assert len(scrubbed_files(out)) == 1 and real(out) == []

    def test_a_scrub_never_pushes_a_real_backup_out(self, populated, out, capsys):
        old = seed_old(out, 3)
        run(capsys, out, "--scrub", "--keep", "1")
        run(capsys, out, "--scrub")  # default keep: real ones untouched too
        assert real(out) == old
        assert 1 <= len(scrubbed_files(out)) <= 2  # two stamps if the clock ticked between runs

    def test_scrubbed_copies_are_pruned_only_when_keep_is_given(self, populated, out, capsys):
        out.mkdir(exist_ok=True)
        for day in (1, 2, 3):
            (out / f"cgw-scrubbed-202601{day:02d}T000000Z.db.gz").write_bytes(b"x")
        run(capsys, out, "--scrub")
        assert len(scrubbed_files(out)) == 4
        run(capsys, out, "--scrub", "--keep", "2")
        assert len(scrubbed_files(out)) == 2

    def test_a_plain_backup_never_prunes_scrubbed_ones(self, populated, out, capsys):
        out.mkdir(exist_ok=True)
        for day in (1, 2, 3):
            (out / f"cgw-scrubbed-202601{day:02d}T000000Z.db.gz").write_bytes(b"x")
        seed_old(out, 3)
        run(capsys, out, "--keep", "1")
        assert len(scrubbed_files(out)) == 3
        assert len(real(out)) == 1


class TestPruneNeverDeletesTheNewFile:
    def test_a_future_dated_backup_does_not_displace_the_new_one(self, populated, out, capsys):
        out.mkdir()
        future = out / "cgw-29990101T000000Z.db.gz"
        future.write_bytes(gzip.compress(b"future"))
        rc, stdout, _ = run(capsys, out, "--keep", "1")
        assert rc == 0
        written = stdout.strip()
        assert os.path.exists(written)
        assert len(real(out)) == 1 and not future.exists()


class TestStaleTemporaries:
    def test_old_own_temp_files_are_removed_and_fresh_ones_kept(self, populated, out, capsys):
        out.mkdir()
        stale = [out / ".backup-old.db", out / ".partial-ab12-cgw-x.db.gz"]
        fresh = [out / ".backup-new.db", out / ".partial-cd34-cgw-x.db.gz"]
        other = out / ".keep-me"
        for path in (*stale, *fresh, other):
            path.write_bytes(b"x")
        long_ago = time.time() - 25 * 3600
        for path in (*stale, other):
            os.utime(path, (long_ago, long_ago))
        assert run(capsys, out)[0] == 0
        assert not any(p.exists() for p in stale)
        assert all(p.exists() for p in fresh) and other.exists()

    def test_a_failed_run_leaves_the_directory_alone(self, env, out, capsys):
        out.mkdir()
        stale = out / ".backup-old.db"
        stale.write_bytes(b"x")
        os.utime(stale, (1, 1))
        assert run(capsys, out)[0] == 1  # no source database
        assert stale.exists()
