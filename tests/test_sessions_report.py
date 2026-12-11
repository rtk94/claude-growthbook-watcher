"""`cgw sessions`: one block per session, read-only, never a traceback."""

import hashlib
import re
import sqlite3
import time

import pytest
from synthetic import SECRET, assistant, system, tool_use, user, write_subagent, write_transcript
from test_flag_views import EVENTS, RUNS

from claude_growthbook_watcher.cli import main
from claude_growthbook_watcher.sessions_report import _cache_flags, _flags, _model

# ADR reading: `cgw sessions [--since WHEN] [--project GLOB] [--model GLOB] [--limit N] [-v]` prints
# a header line (mentions "ingest" and "<n> files"), then per local day a heading
# `YYYY-MM-DD (Weekday)` and one block per session, oldest first. The first line of a block starts
# with the HH:MM start time and the project directory name; the block also shows "<n> prompts",
# "<n> req (+<m> sub)" and a flags line `flags #<wm> (settled #<wm>, <n> pass(es) during)`, which
# says `before log`, `gap?` or `down` instead when coverage is unknown. --project matches the
# project directory name, --model any model the session used, --since works as in `cgw report`,
# --limit keeps the newest N. -v adds per-model rows, the top tools, derived_from and cost_usd.
# ADR reading: failures (no database, a version 1 database, an unreadable file) print a sentence
# to stderr and return 1; a database with no sessions prints a sentence and returns 0.

Z = "2026-12-10T{}.000Z"

CLIENT = {
    "client_kind": "cli",
    "client_coverage_start": "observed",
    "client_coverage_settled": "observed",
    "client_wm_start": 7,
    "client_wm_settled": 9,
    "client_changes_during": 1,
}


def blocks(out: str) -> dict[str, str]:
    """Session blocks keyed by project directory name."""
    found: dict[str, list[str]] = {}
    current = None
    for line in out.splitlines():
        match = re.match(r"\s+\d\d:\d\d\s+(\S+)", line)
        if match:
            current = match.group(1)
            found[current] = [line]
        elif current and line.startswith("   "):
            found[current].append(line)
        else:
            current = None
    return {k: "\n".join(v) for k, v in found.items()}


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    db = tmp_path / "cgw.db"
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

    def session(sid, project, start, model="model-x", extra=()):
        write_transcript(
            root,
            sid,
            assistant(msg=f"{sid}-1", session=sid, ts=Z.format(start), model=model),
            assistant(msg=f"{sid}-2", session=sid, ts=Z.format(start[:-2] + "30"), model=model,
                      block=tool_use(f"tool-{sid}", "Bash")),
            user("hi", session=sid, ts=Z.format(start[:-2] + "31"), uuid=f"{sid}-p1"),
            user("again", session=sid, ts=Z.format(start[:-2] + "32"), uuid=f"{sid}-p2"),
            *extra,
            project=project,
        )  # fmt: skip

    session("sess-old", "-home-user-oldproj", "05:00:00")
    session(
        "sess-new",
        "-home-user-proj",
        "06:40:00",
        model="model-y",
        extra=(
            assistant(msg="sess-new-3", session="sess-new", ts=Z.format("07:20:00"),
                      model="model-y"),
            {"type": "cost-state", "sessionId": "sess-new", "totalCostUSD": 1.25},
            {"type": "derived-from", "sessions": [{"id": "sess-parent", "via": "clear"}]},
            system("model_refusal_no_fallback", session="sess-new", ts=Z.format("07:21:00"),
                   apiRefusalCategory="cyber", originalModel="model-y"),
        ),
    )  # fmt: skip
    write_subagent(
        root,
        "sess-new",
        "ag1",
        assistant(msg="sub-1", session="sess-new", ts=Z.format("06:41:00"), agent="ag1"),
        project="-home-user-proj",
    )
    session("sess-own", "-home-user-ownproj", "06:25:30")
    session("sess-gap", "-home-user-gapproj", "14:00:00")
    session("sess-down", "-home-user-downproj", "18:00:00")
    assert main(["ingest"]) == 0
    conn = sqlite3.connect(db)
    for started, alive, startup, reconstructed in RUNS:
        conn.execute(
            "INSERT INTO collector_runs (started_at, alive_at, startup_flag_events, reconstructed)"
            " VALUES (?, ?, ?, ?)",
            (started, alive, startup, reconstructed),
        )
    for id_, ts, source, key in EVENTS:
        conn.execute(
            "INSERT INTO events (id, ts, source, key, old_json, new_json, attribution)"
            " VALUES (?, ?, ?, ?, 'false', 'true', 'server')",
            (id_, ts, source, key),
        )
    conn.commit()
    conn.close()
    return home, db


def run(capsys, *args):
    capsys.readouterr()
    rc = main(["sessions", *args])
    out = capsys.readouterr()
    return rc, out.out, out.err


class TestFailuresAreSentences:
    def test_a_missing_database_is_reported_and_not_created(self, env, capsys):
        _, db = env
        rc, out, err = run(capsys)
        assert rc == 1
        assert not db.exists() and not db.with_name(db.name + "-wal").exists()
        assert str(db) in err and "Traceback" not in err + out

    def test_a_database_one_version_behind_is_a_sentence_and_is_left_alone(
        self, env, populated, capsys
    ):
        # The live db between installing a new build and the service upgrading it: its views
        # lack the newer columns, so reading it would end in a traceback mid-report.
        _, db = env
        conn = sqlite3.connect(db)
        conn.execute("UPDATE meta SET value = '4' WHERE key = 'schema_version'")
        conn.commit()
        conn.close()
        before = hashlib.sha256(db.read_bytes()).hexdigest()
        rc, out, err = run(capsys)
        assert rc == 1
        assert "version 4" in err and "cgw ingest" in err
        assert "Traceback" not in err + out
        assert hashlib.sha256(db.read_bytes()).hexdigest() == before

    def test_a_version_1_database_is_a_sentence_and_is_left_alone(self, env, capsys):
        from test_store_v2 import V1_DDL

        _, db = env
        conn = sqlite3.connect(db)
        for ddl in V1_DDL:
            conn.execute(ddl)
        conn.execute("INSERT INTO meta VALUES ('schema_version', '1')")
        conn.commit()
        conn.close()
        before = hashlib.sha256(db.read_bytes()).hexdigest()
        rc, out, err = run(capsys)
        assert rc == 1
        assert "ingest" in err.lower() or "version" in err.lower()
        assert "Traceback" not in err + out
        conn = sqlite3.connect(db)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        assert "requests" not in tables  # not migrated by looking at it
        assert hashlib.sha256(db.read_bytes()).hexdigest() == before

    def test_a_file_that_is_not_a_database(self, env, capsys):
        _, db = env
        db.write_text("this is not sqlite" * 100)
        rc, out, err = run(capsys)
        assert rc == 1 and "Traceback" not in err + out and str(db) in err

    def test_a_newer_schema_is_a_sentence(self, env, capsys):
        _, db = env
        from claude_growthbook_watcher.store import Store

        with Store(db):
            pass
        conn = sqlite3.connect(db)
        conn.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
        conn.commit()
        conn.close()
        rc, out, err = run(capsys)
        assert rc == 1 and "newer" in err and "Traceback" not in err

    def test_an_empty_database_says_there_are_no_sessions(self, env, capsys):
        from claude_growthbook_watcher.store import Store

        _, db = env
        with Store(db):
            pass
        rc, out, err = run(capsys)
        assert rc == 0 and "no sessions" in out.lower()

    def test_a_negative_limit_is_rejected_by_the_parser(self, env):
        with pytest.raises(SystemExit) as exc:
            main(["sessions", "--limit", "-1"])
        assert exc.value.code == 2

    def test_a_bad_since_is_a_sentence(self, populated, capsys):
        rc, out, err = run(capsys, "--since", "soon")
        assert rc == 2 and "Traceback" not in err


class TestOutput:
    def test_header_day_heading_and_order(self, populated, capsys):
        rc, out, _ = run(capsys)
        assert rc == 0
        header = out.splitlines()[0].lower()
        assert "ingest" in header and re.search(r"\b\d+ files?\b", header)
        assert "2026-12-10 (Thursday)" in out
        order = [m for m in re.findall(r"-home-user-(\w+)", out)]
        assert order == ["oldproj", "ownproj", "proj", "gapproj", "downproj"]  # oldest first

    def test_a_session_block_shows_its_counts(self, populated, capsys):
        _, out, _ = run(capsys)
        block = blocks(out)["-home-user-proj"]
        assert re.search(r"\b2 prompts?\b", block)
        assert re.search(r"\b3 req \(\+1 sub\)", block)
        assert "06:40" in block

    def test_flags_line_for_a_session_between_two_pushes(self, populated, capsys):
        _, out, _ = run(capsys, "-v")
        assert re.search(
            r"cache flags #2 \(settled #2, 1 pass during\)", blocks(out)["-home-user-proj"]
        )

    def test_flags_line_when_the_sessions_own_startup_caused_the_push(self, populated, capsys):
        _, out, _ = run(capsys, "-v")
        assert re.search(r"cache flags #0 \(settled #2,", blocks(out)["-home-user-ownproj"])

    def test_the_client_line_is_the_default_and_the_cache_line_needs_v(self, populated, capsys):
        # No writer rows in the fixture: the client state is not computed yet.
        _, out, _ = run(capsys)
        block = blocks(out)["-home-user-proj"]
        assert "flags pending ingest" in block and "cache flags" not in block
        _, out, _ = run(capsys, "-v")
        assert "flags pending ingest" in blocks(out)["-home-user-proj"]

    @pytest.mark.parametrize(("passes", "words"), [(0, "0 passes"), (1, "1 pass"), (2, "2 passes")])
    def test_pass_count_is_singular_only_for_one(self, passes, words):
        row = {"flags_wm_start": 2, "flags_wm_settled": 2, "flag_passes_during": passes}
        assert _cache_flags(row) == f"cache flags #2 (settled #2, {words} during)"

    @pytest.mark.parametrize(
        ("changes", "shown"),
        [(0, "0 changes"), (1, "1 change"), (3, "3 changes")],
    )
    def test_client_line_counts_changes(self, changes, shown):
        row = CLIENT | {"client_changes_during": changes}
        assert _flags(row) == f"flags cli #7 (settled #9, {shown} during)"

    def test_client_line_with_unknown_changes_omits_the_count(self):
        assert _flags(CLIENT | {"client_changes_during": None}) == "flags cli #7 (settled #9)"

    def test_desktop_kind_is_shown(self):
        assert _flags(CLIENT | {"client_kind": "desktop"}).startswith("flags desktop #7 ")

    @pytest.mark.parametrize(
        ("coverage", "word"),
        [
            ("unmapped", "client?"),
            ("pending", "pending ingest"),
            ("no_state", "no client state"),
            ("ambiguous", "writer?"),
            ("before_log", "before log"),
            ("gap_changed", "gap?"),
            ("down", "down"),
        ],
    )
    def test_uncovered_start_shows_a_reason_not_a_watermark(self, coverage, word):
        row = CLIENT | {
            "client_coverage_start": coverage,
            "client_wm_start": None,
            "client_wm_settled": None,
            "client_coverage_settled": coverage,
            "client_changes_during": None,
        }
        assert _flags(row) == f"flags {word}"

    def test_uncovered_start_with_a_covered_settled_state(self):
        row = CLIENT | {
            "client_coverage_start": "no_state",
            "client_wm_start": None,
            "client_changes_during": 2,
        }
        assert _flags(row) == "flags no client state (settled #9, 2 changes during)"

    def test_covered_start_with_an_uncovered_settled_state(self):
        row = CLIENT | {"client_wm_settled": None, "client_coverage_settled": "ambiguous"}
        assert _flags(row) == "flags cli #7 (settled writer?, 1 change during)"

    @pytest.mark.parametrize(
        ("model_switches", "effort_switches", "shown"),
        [
            (0, 0, "opus-5/high"),
            (1, 0, "opus-5/high (+1 switch)"),
            (1, 1, "opus-5/high (+2 switches)"),
        ],
    )
    def test_switch_count_is_singular_only_for_one(self, model_switches, effort_switches, shown):
        row = {
            "model": "claude-opus-5",
            "effort": "high",
            "model_switches": model_switches,
            "effort_switches": effort_switches,
        }
        assert _model(row) == shown

    @pytest.mark.parametrize(
        ("project", "word"),
        [("oldproj", "before log"), ("gapproj", "gap?"), ("downproj", "down")],
    )
    def test_unknown_coverage_shows_a_word_not_a_watermark(self, populated, capsys, project, word):
        _, out, _ = run(capsys)
        block = blocks(out)[f"-home-user-{project}"]
        assert word in block and "flags #" not in block  # the cache line is for -v

    def test_no_text_from_the_transcripts_is_shown(self, populated, capsys):
        _, out, err = run(capsys, "-v")
        assert SECRET not in out + err


class TestFilters:
    def test_project_glob(self, populated, capsys):
        _, out, _ = run(capsys, "--project", "*oldproj")
        assert list(blocks(out)) == ["-home-user-oldproj"]

    def test_model_glob_matches_any_model_the_session_used(self, populated, capsys):
        _, out, _ = run(capsys, "--model", "model-y")
        assert list(blocks(out)) == ["-home-user-proj"]

    def test_since(self, populated, capsys):
        _, out, _ = run(capsys, "--since", "2026-12-10T12:00:00+00:00")
        assert list(blocks(out)) == ["-home-user-gapproj", "-home-user-downproj"]

    def test_limit_keeps_the_newest(self, populated, capsys):
        _, out, _ = run(capsys, "--limit", "2")
        assert list(blocks(out)) == ["-home-user-gapproj", "-home-user-downproj"]

    def test_a_filter_matching_nothing_says_so(self, populated, capsys):
        rc, out, _ = run(capsys, "--project", "nope*")
        assert rc == 0 and blocks(out) == {} and "no sessions" in out.lower()


class TestVerbose:
    def test_default_is_terse(self, populated, capsys):
        _, out, _ = run(capsys, "--project", "*-proj")
        assert "sess-parent" not in out and "1.25" not in out

    def test_verbose_adds_models_tools_ancestry_and_cost(self, populated, capsys):
        _, out, _ = run(capsys, "-v", "--project", "*-proj")
        assert "sess-parent" in out
        assert "1.25" in out
        assert "model-y" in out and "Bash" in out


class TestReadOnly:
    def test_it_does_not_change_the_database(self, populated, capsys):
        _, db = populated
        before = hashlib.sha256(db.read_bytes()).hexdigest()
        run(capsys)
        run(capsys, "-v")
        assert hashlib.sha256(db.read_bytes()).hexdigest() == before

    def test_it_answers_while_another_process_holds_the_write_lock(self, populated, capsys):
        _, db = populated
        writer = sqlite3.connect(db, isolation_level=None)
        writer.execute("BEGIN IMMEDIATE")
        try:
            started = time.monotonic()
            rc, out, _ = run(capsys)
            assert rc == 0 and blocks(out)
            assert time.monotonic() - started < 3  # not queued behind the 5 s busy timeout
        finally:
            writer.execute("ROLLBACK")
            writer.close()
