"""ADR 0006 stage 3: per-client coverage in ``flagstate.client_coverage`` and the SQL views.

Interpretation choices (the implementer must follow them):

* ``client_coverage(ts, kind, version, writers, runs, passes)`` takes ISO ``utc_iso`` strings and
  plain mappings that look like the table/view rows: ``writers`` are ``flag_writers`` rows (keys
  ``ts, watermark, status, kind, version, how, votes, prev_ts, state_ts, changes``), ``runs`` are
  ``collector_runs`` rows (``started_at, alive_at, startup_flag_events``) and ``passes`` are
  ``flag_passes`` rows (``ts, watermark, changes``). It returns
  ``(client_coverage, client_wm, client_state_ts)``.
* ``client_wm`` and ``client_state_ts`` are None unless the coverage is ``observed`` or
  ``gap_quiet`` (the ADR defines ``client_wm`` that way; ``client_state_ts`` is pinned the same).
* ``client_kind`` is the kind from ``sessions.entrypoint`` (``cli`` / ``claude-desktop``) even when
  ``cc_version`` is NULL; ``unmapped`` is then the coverage, not the kind.
* ``pending`` compares against the *newest* ``flag_writers`` row: some flag pass at or before the
  request is newer than it. A pass after the request does not make it pending. Every row status
  counts for "newest", ``not_a_fetch`` included.
* Only ``ambiguous_kind`` rows, and ``ambiguous_version`` rows of the request's own kind, strictly
  after the profile's pass and at or before the request, make it ``ambiguous``. ``not_a_fetch``
  rows never do.
* ``gap_changed`` looks for a run with ``pass_ts < started_at <= request_ts`` and
  ``startup_flag_events`` of NULL or not 0.
* A session's version is the ``cc_version`` of its earliest request; ``client_changes_during``
  counts distinct ``ts`` of ``status = 'server'`` rows of ``client_flag_changes`` for that exact
  ``(kind, version)`` in ``(start_ts, end_ts]``.
"""

import sqlite3
import time
from datetime import UTC, datetime, timedelta

import pytest
from test_writers_store import V as WV
from test_writers_store import iso, seed_interleaved, seed_session

from claude_growthbook_watcher.flagstate import client_coverage
from claude_growthbook_watcher.records import Facts
from claude_growthbook_watcher.store import _V1, _V2, _V3, _V4, Store

DAY = datetime(2026, 12, 10, tzinfo=UTC)
V = "2.1.341"
V2 = "2.1.345"
KINDS = {"cli": "cli", "claude-desktop": "desktop", "sdk-cli": "headless"}


def t(hms: str) -> str:
    parts = [int(p) for p in hms.split(":")]
    h, m, s = (parts + [0, 0])[:3]
    return (DAY + timedelta(hours=h, minutes=m, seconds=s)).isoformat(timespec="microseconds")


def W(ts, kind="cli", version=V, state=None, status="assigned"):
    """A flag_writers row spec; the watermark comes from the pass list."""
    return {"ts": ts, "kind": kind, "version": version, "state": state or ts, "status": status}


def AMB_KIND(ts):
    return W(ts, None, None, None, "ambiguous_kind") | {"state": None}


def AMB_VER(ts, kind="cli"):
    return W(ts, kind, None, None, "ambiguous_version") | {"state": None}


def NOT_FETCH(ts):
    return W(ts, None, None, None, "not_a_fetch") | {"state": None}


RUN = ("06:00", "20:00", 0)
CASES = []


def case(name, *, req="07:30", entry="cli", version=V, runs=(RUN,), passes=(), writers=(), want):
    CASES.append(
        pytest.param(
            {
                "req": req,
                "entry": entry,
                "version": version,
                "runs": list(runs),
                "passes": list(passes),
                "writers": list(writers),
                "want": want,
            },  # fmt: skip
            id=name,
        )
    )


def watermark(passes, ts):
    return 10 * (list(passes).index(ts) + 1) if ts in passes else 0


# ---- 1. unmapped
case("unmapped_other_entrypoint", entry="claude-vscode", passes=["06:30"], writers=[W("06:30")],
     want=("unmapped", None, None))  # fmt: skip
case("unmapped_empty_entrypoint", entry="", passes=["06:30"], writers=[W("06:30")],
     want=("unmapped", None, None))  # fmt: skip
case("unmapped_null_entrypoint", entry=None, passes=["06:30"], writers=[W("06:30")],
     want=("unmapped", None, None))  # fmt: skip
case("unmapped_null_version", version=None, passes=["06:30"], writers=[W("06:30")],
     want=("unmapped", None, None))  # fmt: skip
case("unmapped_beats_before_log", req="05:00", entry="claude-vscode",
     want=("unmapped", None, None))  # fmt: skip
# ---- headless runs join their own passes only (issue #47)
case("headless_sees_its_own_pass", entry="sdk-cli", passes=["06:30", "07:00"],
     writers=[W("06:30", "headless"), W("07:00", "desktop")],
     want=("observed", 10, "06:30"))  # fmt: skip
case("headless_without_a_pass_has_no_state", entry="sdk-cli", passes=["06:30"],
     writers=[W("06:30", "desktop")], want=("no_state", None, None))  # fmt: skip
# ---- 2. cache-level coverage passes through
case("before_log_beats_pending", req="05:00", want=("before_log", None, None))
case("down_beats_pending", req="09:00", runs=[("06:00", "08:00", 0)],
     want=("down", None, None))  # fmt: skip
case("down", req="09:00", runs=[("06:00", "08:00", 0)], passes=["07:00"], writers=[W("07:00")],
     want=("down", None, None))  # fmt: skip
case("cache_gap_changed", req="09:00", runs=[("06:00", "08:00", 0), ("10:00", "12:00", 3)],
     passes=["07:00"], writers=[W("07:00")], want=("gap_changed", None, None))  # fmt: skip
case("cache_gap_changed_null_count", req="09:00",
     runs=[("06:00", "08:00", 0), ("10:00", "12:00", None)], passes=["07:00"],
     writers=[W("07:00")], want=("gap_changed", None, None))  # fmt: skip
# ---- 7 (end). gap_quiet keeps the profile's pass
case("gap_quiet", req="09:00", runs=[("06:00", "08:00", 0), ("10:00", "12:00", 0)],
     passes=["07:00"], writers=[W("07:00")], want=("gap_quiet", 10, "07:00"))  # fmt: skip
# ---- 3. pending
case("pending_empty_table", want=("pending", None, None))
case("pending_passes_but_no_rows", passes=["06:30"], want=("pending", None, None))
case("pending_a_newer_pass_has_no_row", passes=["06:30", "07:00"], writers=[W("06:30")],
     want=("pending", None, None))  # fmt: skip
case("not_pending_when_the_unassigned_pass_is_after_the_request", passes=["06:30", "08:00"],
     writers=[W("06:30")], want=("observed", 10, "06:30"))  # fmt: skip
case("not_a_fetch_row_counts_as_assigned_work", passes=["06:30", "07:00"],
     writers=[W("06:30"), NOT_FETCH("07:00")], want=("observed", 10, "06:30"))  # fmt: skip
# Pending is by watermark, not by time: after a clock step back a pass can have an older ts and a
# higher event id than every assigned pass (stage 2 sorts by watermark too).
case("pending_by_watermark_when_the_unassigned_pass_has_an_older_ts", passes=["07:00", "06:30"],
     writers=[W("07:00")], want=("pending", None, None))  # fmt: skip
case("not_pending_when_the_unassigned_pass_has_a_lower_id_but_a_newer_ts",
     passes=["07:00", "06:30"], writers=[W("06:30")],
     want=("observed", 20, "06:30"))  # fmt: skip
# ---- 4. no_state
case("no_state_cli_request_while_only_desktop_passes", passes=["06:30"],
     writers=[W("06:30", "desktop")], want=("no_state", None, None))  # fmt: skip
case("no_state_for_another_version", version=V2, passes=["06:30"], writers=[W("06:30")],
     want=("no_state", None, None))  # fmt: skip
case("no_state_before_the_versions_first_pass", req="06:45", version=V2,
     passes=["06:30", "07:00"], writers=[W("06:30"), W("07:00", version=V2)],
     want=("no_state", None, None))  # fmt: skip
case("no_state_beats_ambiguous", passes=["06:30"], writers=[AMB_KIND("06:30")],
     want=("no_state", None, None))  # fmt: skip
# ---- 5. ambiguous
case("ambiguous_kind_in_between", passes=["06:30", "07:00"],
     writers=[W("06:30"), AMB_KIND("07:00")], want=("ambiguous", None, None))  # fmt: skip
case("ambiguous_version_of_the_same_kind", passes=["06:30", "07:00"],
     writers=[W("06:30"), AMB_VER("07:00", "cli")], want=("ambiguous", None, None))  # fmt: skip
case("ambiguous_version_of_the_other_kind_is_harmless", passes=["06:30", "07:00"],
     writers=[W("06:30"), AMB_VER("07:00", "desktop")], want=("observed", 10, "06:30"))  # fmt: skip
case("desktop_request_ambiguous_version_of_cli_is_harmless", entry="claude-desktop",
     passes=["06:30", "07:00"], writers=[W("06:30", "desktop"), AMB_VER("07:00", "cli")],
     want=("observed", 10, "06:30"))  # fmt: skip
case("ambiguous_kind_before_the_profiles_pass_is_harmless", passes=["06:00", "06:30"],
     writers=[AMB_KIND("06:00"), W("06:30")], want=("observed", 20, "06:30"))  # fmt: skip
case("ambiguous_kind_after_the_request_is_harmless", passes=["06:30", "08:00"],
     writers=[W("06:30"), AMB_KIND("08:00")], want=("observed", 10, "06:30"))  # fmt: skip
case("ambiguous_beats_gap_changed", runs=[("06:00", "07:10", 0), ("07:15", "20:00", 3)],
     passes=["06:30", "07:00"], writers=[W("06:30"), AMB_KIND("07:00")],
     want=("ambiguous", None, None))  # fmt: skip
# ---- 6. gap_changed from a later run
GAP_RUNS = [("06:00", "07:10", 0), ("07:15", "20:00", 3)]
case("gap_changed_by_a_run_after_the_pass", runs=GAP_RUNS, passes=["06:30"],
     writers=[W("06:30")], want=("gap_changed", None, None))  # fmt: skip
case("run_with_zero_startup_events_is_harmless",
     runs=[("06:00", "07:10", 0), ("07:15", "20:00", 0)], passes=["06:30"],
     writers=[W("06:30")], want=("observed", 10, "06:30"))  # fmt: skip
case("run_with_null_startup_events_counts_as_changed",
     runs=[("06:00", "07:10", 0), ("07:15", "20:00", None)], passes=["06:30"],
     writers=[W("06:30")], want=("gap_changed", None, None))  # fmt: skip
case("a_run_started_before_the_pass_is_harmless",
     runs=[("06:00", "06:40", 0), ("06:45", "20:00", 3)], passes=["07:00"],
     writers=[W("07:00")], want=("observed", 10, "07:00"))  # fmt: skip
case("a_run_started_exactly_at_the_pass_is_harmless",
     runs=[("06:00", "06:59", 0), ("07:00", "20:00", 3)], passes=["07:00"],
     writers=[W("07:00")], want=("observed", 10, "07:00"))  # fmt: skip
case("a_run_started_exactly_at_the_request_counts",
     runs=[("06:00", "07:10", 0), ("07:30", "20:00", 3)], passes=["06:30"],
     writers=[W("06:30")], want=("gap_changed", None, None))  # fmt: skip
# ---- 7. observed
case("observed_takes_the_latest_cli_pass_and_skips_desktop_ones",
     passes=["06:30", "07:00", "07:15"],
     writers=[W("06:30"), W("07:00", state="06:30"), W("07:15", "desktop")],
     want=("observed", 20, "06:30"))  # fmt: skip
case("a_pass_at_the_request_ts_is_included", req="07:00", passes=["06:30", "07:00"],
     writers=[W("06:30"), W("07:00")], want=("observed", 20, "07:00"))  # fmt: skip
case("the_version_matters", passes=["06:30", "07:00"],
     writers=[W("06:30"), W("07:00", version=V2)], want=("observed", 10, "06:30"))  # fmt: skip
case("the_newer_version_takes_its_own_pass", version=V2, passes=["06:30", "07:00"],
     writers=[W("06:30"), W("07:00", version=V2)], want=("observed", 20, "07:00"))  # fmt: skip
case("a_desktop_request_takes_the_desktop_pass", entry="claude-desktop",
     passes=["06:30", "07:00"], writers=[W("06:30", "desktop"), W("07:00")],
     want=("observed", 10, "06:30"))  # fmt: skip


def expand(c):
    passes = c["passes"]
    runs = [
        {"started_at": t(a), "alive_at": t(b), "startup_flag_events": n, "reconstructed": 0}
        for a, b, n in c["runs"]
    ]
    pass_rows = [{"ts": t(p), "watermark": watermark(passes, p), "changes": 1} for p in passes]
    writers = [
        {
            "ts": t(w["ts"]), "watermark": watermark(passes, w["ts"]), "status": w["status"],
            "kind": w["kind"], "version": w["version"], "how": None, "votes": "",
            "prev_ts": None, "state_ts": t(w["state"]) if w["state"] else None, "changes": None,
        }
        for w in c["writers"]
    ]  # fmt: skip
    want = c["want"]
    return runs, pass_rows, writers, (want[0], want[1], t(want[2]) if want[2] else None)


def seed(path, c, session="s", ts_override=None):
    """Write the case into a database: runs, one event per pass, writer rows, one request."""
    runs, pass_rows, writers, _ = expand(c)
    with Store(path) as store:
        sess = {"session_id": session}
        if c["entry"] is not None:
            sess["entrypoint"] = c["entry"]
        store.write_facts(
            Facts(
                requests=[
                    {
                        "message_id": "m",
                        "session_id": session,
                        "ts": t(c["req"]),
                        "model": "x",
                        "cc_version": c["version"],
                    }  # fmt: skip
                ],
                sessions=[sess],
            )
        )
    conn = sqlite3.connect(path)
    for r in runs:
        conn.execute(
            "INSERT INTO collector_runs (started_at, alive_at, startup_flag_events, reconstructed)"
            " VALUES (?, ?, ?, ?)",
            (r["started_at"], r["alive_at"], r["startup_flag_events"], 0),
        )
    for p in pass_rows:
        conn.execute(
            "INSERT INTO events (id, ts, source, key, old_json, new_json, attribution)"
            " VALUES (?, ?, 'flags', ?, 'false', 'true', 'server')",
            (p["watermark"], p["ts"], f"flags.k{p['watermark']}"),
        )
    for w in writers:
        conn.execute(
            "INSERT INTO flag_writers (ts, watermark, status, kind, version, how, votes, prev_ts,"
            " state_ts, changes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            tuple(w[k] for k in ("ts", "watermark", "status", "kind", "version", "how", "votes",
                                 "prev_ts", "state_ts", "changes")),
        )  # fmt: skip
    conn.commit()
    conn.close()


def rows(path, sql, params=()):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "cgw.db"
    with Store(path):
        pass
    return path


# ------------------------------------------------------------------ one table, two engines


@pytest.mark.parametrize("c", CASES)
def test_python_function(c):
    runs, pass_rows, writers, want = expand(c)
    kind = KINDS.get(c["entry"])
    got = client_coverage(t(c["req"]), kind, c["version"], writers, runs, pass_rows)
    assert tuple(got) == want


@pytest.mark.parametrize("c", CASES)
def test_sql_view(db, c):
    seed(db, c)
    (row,) = rows(
        db,
        "SELECT client_kind, client_wm, client_state_ts, client_coverage FROM requests_flagged",
    )
    _, _, _, want = expand(c)
    assert (row["client_coverage"], row["client_wm"], row["client_state_ts"]) == want
    assert row["client_kind"] == KINDS.get(c["entry"])


def test_the_cache_level_columns_are_unchanged_where_the_client_columns_differ(db):
    name = "observed_takes_the_latest_cli_pass_and_skips_desktop_ones"
    seed(db, CASES[[p.id for p in CASES].index(name)].values[0])
    (row,) = rows(db, "SELECT flags_wm, coverage, client_wm FROM requests_flagged")
    # Desktop pushed last at 07:15 (watermark 30): the cache-level view says so, the client one not.
    assert (row["flags_wm"], row["coverage"], row["client_wm"]) == (30, "observed", 20)


def test_every_request_column_is_still_there(db):
    seed(db, CASES[[p.id for p in CASES].index("gap_quiet")].values[0])
    (row,) = rows(db, "SELECT * FROM requests_flagged")
    assert {"message_id", "session_id", "ts", "cc_version", "flags_wm", "coverage"} <= set(row)
    assert {"client_kind", "client_wm", "client_state_ts", "client_coverage"} <= set(row)


def test_the_view_is_computed_not_stored(db):
    c = CASES[[p.id for p in CASES].index("pending_a_newer_pass_has_no_row")].values[0]
    seed(db, c)
    assert rows(db, "SELECT client_coverage FROM requests_flagged")[0]["client_coverage"] == (
        "pending"
    )
    conn = sqlite3.connect(db)  # ingest assigns the pass
    conn.execute(
        "INSERT INTO flag_writers (ts, watermark, status, kind, version, state_ts, changes)"
        " VALUES (?, 20, 'assigned', 'cli', ?, ?, 0)",
        (t("07:00"), V, t("06:30")),
    )
    conn.commit()
    conn.close()
    (row,) = rows(db, "SELECT client_wm, client_state_ts, client_coverage FROM requests_flagged")
    assert (row["client_wm"], row["client_state_ts"], row["client_coverage"]) == (
        20,
        t("06:30"),
        "observed",
    )


def test_readable_through_a_read_only_store(db):
    seed(db, CASES[[p.id for p in CASES].index("gap_quiet")].values[0])
    with Store(db, read_only=True) as store:
        (row,) = store._conn.execute("SELECT client_wm FROM requests_flagged").fetchall()
    assert row[0] == 10


# ------------------------------------------------------------------ session_metrics


def session_case(db, requests, writers, passes, entry="cli", runs=(RUN,)):
    """Requests: (message_id, 'HH:MM[:SS]', version). Returns nothing; seeds a session ``s``."""
    first = requests[0]
    c = {
        "req": first[1], "entry": entry, "version": first[2], "runs": list(runs),
        "passes": passes, "writers": writers, "want": ("", None, None),
    }  # fmt: skip
    seed(db, c)
    with Store(db) as store:
        store.write_facts(
            Facts(
                requests=[
                    {
                        "message_id": m,
                        "session_id": "s",
                        "ts": t(ts),
                        "model": "x",
                        "cc_version": v,
                    }  # fmt: skip
                    for m, ts, v in requests
                ]
            )
        )


def add_changes(db, spec):
    """spec: (ts, kind, version, key, status)."""
    conn = sqlite3.connect(db)
    for ts, kind, version, key, status in spec:
        conn.execute(
            "INSERT INTO client_flag_changes (ts, kind, version, prev_ts, key, old_json, new_json,"
            " status) VALUES (?, ?, ?, ?, ?, '0', '1', ?)",
            (t(ts), kind, version, t("06:00"), key, status),
        )
    conn.commit()
    conn.close()


def one_session(db):
    (row,) = rows(db, "SELECT * FROM session_metrics WHERE session_id = 's'")
    return row


class TestSessionMetrics:
    def test_the_start_and_settled_columns(self, db):
        # Starts 10:00:00; the profile's own pass lands at 10:00:30, inside the settling window.
        session_case(
            db,
            [("m1", "10:00", V), ("m2", "11:00", V)],
            passes=["09:30", "10:00:30"],
            writers=[W("09:30"), W("10:00:30", state="10:00:30")],
        )
        row = one_session(db)
        assert (row["client_kind"], row["client_version"]) == ("cli", V)
        assert (row["client_wm_start"], row["client_state_start"]) == (10, t("09:30"))
        assert row["client_coverage_start"] == "observed"
        assert (row["client_wm_settled"], row["client_coverage_settled"]) == (20, "observed")

    def test_no_state_at_start_but_a_pass_inside_the_settling_window(self, db):
        session_case(
            db,
            [("m1", "10:00", V), ("m2", "11:00", V)],
            passes=["10:00:30"],
            writers=[W("10:00:30")],
        )
        row = one_session(db)
        assert row["client_wm_start"] is None
        assert row["client_state_start"] is None
        assert row["client_coverage_start"] == "no_state"
        assert (row["client_wm_settled"], row["client_coverage_settled"]) == (10, "observed")

    def test_a_session_spanning_two_versions_uses_its_first_requests_version(self, db):
        session_case(
            db,
            [("m1", "10:00", V), ("m2", "11:00", V2)],
            passes=["09:30", "10:00:30", "10:30"],
            writers=[W("09:30"), W("10:00:30"), W("10:30", version=V2)],
        )
        row = one_session(db)
        assert row["client_version"] == V
        assert (row["client_wm_start"], row["client_wm_settled"]) == (10, 20)

    def test_a_desktop_session(self, db):
        session_case(
            db,
            [("m1", "10:00", V), ("m2", "11:00", V)],
            entry="claude-desktop",
            passes=["09:30", "09:45"],
            writers=[W("09:30", "desktop"), W("09:45")],
        )
        row = one_session(db)
        assert (row["client_kind"], row["client_wm_start"]) == ("desktop", 10)

    @pytest.mark.parametrize("entry", ["claude-vscode", "", None])
    def test_an_unmapped_session(self, db, entry):
        session_case(
            db,
            [("m1", "10:00", V), ("m2", "11:00", V)],
            entry=entry,
            passes=["09:30"],
            writers=[W("09:30")],
        )
        row = one_session(db)
        assert row["client_kind"] is None
        assert (row["client_wm_start"], row["client_coverage_start"]) == (None, "unmapped")
        assert (row["client_wm_settled"], row["client_coverage_settled"]) == (None, "unmapped")

    def test_a_session_without_a_version_is_unmapped(self, db):
        session_case(
            db,
            [("m1", "10:00", None), ("m2", "11:00", None)],
            passes=["09:30"],
            writers=[W("09:30")],
        )
        row = one_session(db)
        assert (row["client_kind"], row["client_version"]) == ("cli", None)
        assert row["client_coverage_start"] == "unmapped"

    def test_cache_level_columns_stay(self, db):
        session_case(
            db,
            [("m1", "10:00", V), ("m2", "11:00", V)],
            passes=["09:30", "09:45"],
            writers=[W("09:30"), W("09:45", "desktop")],
        )
        row = one_session(db)
        assert (row["flags_wm_start"], row["client_wm_start"]) == (20, 10)
        assert row["coverage_start"] == "observed"

    def changes(self, db, spec):
        session_case(
            db,
            [("m1", "10:00", V), ("m2", "11:00", V)],
            passes=["09:30"],
            writers=[W("09:30")],
        )
        add_changes(db, spec)
        return one_session(db)["client_changes_during"]

    def test_counts_distinct_server_timestamps_of_the_profile_in_the_window(self, db):
        spec = [
            ("10:00:30", "cli", V, "flags.a", "server"),
            ("10:00:30", "cli", V, "flags.b", "server"),  # same pass: counts once
            ("10:40", "cli", V, "flags.a", "server"),
            ("11:00", "cli", V, "flags.a", "server"),  # exactly at end_ts: included
        ]
        assert self.changes(db, spec) == 3

    def test_bounds_are_start_exclusive_end_inclusive(self, db):
        spec = [
            ("09:59", "cli", V, "flags.a", "server"),
            ("10:00", "cli", V, "flags.b", "server"),  # exactly at start_ts: not during
            ("11:00:01", "cli", V, "flags.c", "server"),
        ]
        assert self.changes(db, spec) == 0

    def test_flaps_are_not_counted(self, db):
        spec = [
            ("10:20", "cli", V, "flags.a", "flap"),
            ("10:25", "cli", V, "flags.a", "flap"),
            ("10:40", "cli", V, "flags.a", "server"),
        ]
        assert self.changes(db, spec) == 1

    def test_another_profile_is_not_counted(self, db):
        spec = [
            ("10:10", "desktop", V, "flags.a", "server"),
            ("10:20", "cli", V2, "flags.a", "server"),
            ("10:30", "cli", V, "flags.a", "server"),
        ]
        assert self.changes(db, spec) == 1

    def test_a_flap_and_a_server_change_at_one_ts_count_once(self, db):
        spec = [
            ("10:30", "cli", V, "flags.a", "flap"),
            ("10:30", "cli", V, "flags.b", "server"),
        ]
        assert self.changes(db, spec) == 1

    def test_none_is_zero(self, db):
        assert self.changes(db, []) == 0

    def test_a_session_spanning_two_versions_counts_the_first_versions_changes(self, db):
        session_case(
            db,
            [("m1", "10:00", V), ("m2", "11:00", V2)],
            passes=["09:30"],
            writers=[W("09:30")],
        )
        add_changes(
            db,
            [
                ("10:20", "cli", V, "flags.a", "server"),
                ("10:30", "cli", V2, "flags.a", "server"),
                ("10:40", "cli", V2, "flags.b", "server"),
            ],
        )
        assert one_session(db)["client_changes_during"] == 1

    def test_start_and_settled_coverage_differ_when_the_collector_starts_in_between(self, db):
        # The run begins at 10:00:30: before_log at the 10:00 start, observed at 10:01 settled.
        passes, writers = ["10:00:40"], [W("10:00:40")]
        session_case(
            db,
            [("m1", "10:00", V), ("m2", "11:00", V)],
            passes=passes,
            writers=writers,
            runs=[("10:00:30", "20:00", 0)],
        )
        row = one_session(db)
        assert (row["coverage_start"], row["coverage_settled"]) == ("before_log", "observed")
        assert (row["client_coverage_start"], row["client_wm_start"]) == ("before_log", None)
        assert (row["client_coverage_settled"], row["client_wm_settled"]) == ("observed", 10)
        assert row["client_state_start"] is None
        runs = [{"started_at": t("10:00:30"), "alive_at": t("20:00"), "startup_flag_events": 0}]
        pass_rows = [{"ts": t("10:00:40"), "watermark": 10, "changes": 1}]
        wrows = [
            {"ts": t("10:00:40"), "watermark": 10, "status": "assigned", "kind": "cli",
             "version": V, "state_ts": t("10:00:40")},
        ]  # fmt: skip
        start = client_coverage(t("10:00"), "cli", V, wrows, runs, pass_rows)
        settled = client_coverage(row["settled_ts"], "cli", V, wrows, runs, pass_rows)
        assert start[0] == row["client_coverage_start"]
        assert (settled[0], settled[1]) == (row["client_coverage_settled"], 10)

    def test_start_down_and_settled_observed_are_told_apart(self, db):
        # First run ended 09:00 (alive_at); the second starts 10:00:30. Start 10:00 is in a gap
        # whose next run changed flags; settled 10:01 is observed.
        session_case(
            db,
            [("m1", "10:00", V), ("m2", "11:00", V)],
            passes=["10:00:40"],
            writers=[W("10:00:40")],
            runs=[("06:00", "09:00", 0), ("10:00:30", "20:00", 3)],
        )
        row = one_session(db)
        assert row["client_coverage_start"] == "gap_changed"
        assert row["client_coverage_settled"] == "observed"

    @pytest.mark.parametrize("entry", ["claude-vscode", None])
    def test_changes_during_is_null_when_the_session_is_unmapped(self, db, entry):
        session_case(
            db,
            [("m1", "10:00", V), ("m2", "11:00", V)],
            entry=entry,
            passes=["09:30"],
            writers=[W("09:30")],
        )
        add_changes(db, [("10:30", "cli", V, "flags.a", "server")])
        assert one_session(db)["client_changes_during"] is None

    def test_changes_during_is_null_when_the_start_is_pending(self, db):
        session_case(
            db,
            [("m1", "10:00", V), ("m2", "11:00", V)],
            passes=["09:30", "09:45"],
            writers=[W("09:30")],  # the 09:45 pass has no row yet
        )
        add_changes(db, [("10:30", "cli", V, "flags.a", "server")])
        row = one_session(db)
        assert row["client_coverage_start"] == "pending"
        assert row["client_changes_during"] is None


# ------------------------------------------------------------------ end to end


def test_interleaved_clients_never_borrow_the_other_clients_pass(db):
    # Passes: 0 D(baseline), 30 C, 60 D, 90 C, 120 D, 150 C, 180 D, 210 C.
    with Store(db) as store:
        seed_interleaved(store)
        cli_minutes = [5, 45, 75, 105, 135, 165, 195, 225]
        desk_minutes = [15, 45, 75, 195]
        seed_session(store, "cli2", "cli", [(f"c{m}", m, WV) for m in cli_minutes])
        seed_session(store, "desk2", "claude-desktop", [(f"d{m}", m, WV) for m in desk_minutes])
        store._conn.execute(
            "INSERT INTO collector_runs (started_at, alive_at, startup_flag_events, reconstructed)"
            " VALUES (?, ?, 0, 0)",
            (iso(-60), iso(400)),
        )
        store._conn.commit()
        store.rebuild_writers()
    out = rows(
        db,
        "SELECT r.message_id, r.session_id, r.flags_wm, r.client_kind, r.client_wm,"
        " r.client_coverage, w.kind AS wkind, w.ts AS wts, wl.kind AS last_kind"
        " FROM requests_flagged r"
        " LEFT JOIN flag_writers w ON w.watermark = r.client_wm"
        " LEFT JOIN flag_writers wl ON wl.watermark = r.flags_wm"
        " WHERE r.session_id IN ('cli2', 'desk2')",
    )
    assert len(out) == len(cli_minutes) + len(desk_minutes)
    for r in out:
        if r["client_wm"] is not None:
            assert r["wkind"] == r["client_kind"], r  # the invariant
    cli = {r["message_id"]: r for r in out if r["session_id"] == "cli2"}
    assert not any(r["wkind"] == "desktop" for r in cli.values())
    assert cli["c5"]["client_coverage"] == "no_state"  # only the Desktop baseline exists yet
    want = {45: 30, 75: 30, 105: 90, 135: 90, 165: 150, 195: 150, 225: 210}
    for minute, pass_minute in want.items():
        r = cli[f"c{minute}"]
        assert (r["client_coverage"], r["wts"]) == ("observed", iso(pass_minute)), minute
    # While Desktop wrote last, the cache-level watermark is Desktop's and the client one is not.
    diverged = [r for r in cli.values() if r["client_wm"] not in (None, r["flags_wm"])]
    assert {r["message_id"] for r in diverged} == {"c75", "c135", "c195"}
    assert all(r["last_kind"] == "desktop" for r in diverged)
    desk = {r["message_id"]: r for r in out if r["session_id"] == "desk2"}
    assert {k: v["wts"] for k, v in desk.items()} == {
        "d15": iso(0), "d45": iso(0), "d75": iso(60), "d195": iso(180),
    }  # fmt: skip


# ------------------------------------------------------------------ upgrade


def test_a_v4_database_gets_the_client_columns_on_upgrade(db_path_v4):
    """The views are only created by a migration, so v5 must recreate them (a fresh database
    would get the current views from v3 and hide a missing step)."""
    conn = sqlite3.connect(db_path_v4)
    before = {r[1] for r in conn.execute("PRAGMA table_info(requests_flagged)")}
    assert "client_coverage" not in before  # the precondition: the v4 views
    conn.close()
    with Store(db_path_v4):
        pass
    conn = sqlite3.connect(db_path_v4)
    conn.execute(
        "INSERT INTO flag_writers (ts, watermark, status, kind, version, state_ts, changes)"
        " VALUES (?, 0, 'assigned', 'desktop', ?, ?, 0)",
        (t("06:30"), V, t("06:30")),
    )  # only a Desktop pass: the CLI request is no_state, not pending
    try:
        assert conn.execute("SELECT client_coverage FROM requests_flagged").fetchall() == [
            ("no_state",)
        ]
        assert conn.execute("SELECT client_changes_during FROM session_metrics").fetchall() == [
            (0,)
        ]
    finally:
        conn.close()


@pytest.fixture
def db_path_v4(tmp_path):
    """A schema-v4 database whose views are the v4 ones (no ``client_*`` columns)."""
    path = tmp_path / "v4.db"
    conn = sqlite3.connect(path)
    for statement in (*_V1, *_V2, *_V3, *_V4):
        conn.execute(statement)
    for name in ("session_metrics", "session_base", "requests_flagged"):
        conn.execute(f"DROP VIEW IF EXISTS {name}")
    conn.execute(
        "CREATE VIEW requests_flagged AS SELECT r.*, 0 AS flags_wm, 'observed' AS coverage"
        " FROM requests r"
    )
    conn.execute(
        "CREATE VIEW session_metrics AS SELECT session_id, 0 AS flags_wm_start FROM sessions"
    )
    conn.execute("INSERT INTO meta VALUES ('schema_version', '4')")
    conn.execute(
        "INSERT INTO collector_runs (started_at, alive_at, startup_flag_events, reconstructed)"
        " VALUES (?, ?, 0, 0)",
        (t("06:00"), t("20:00")),
    )
    conn.execute("INSERT INTO sessions (session_id, entrypoint) VALUES ('s', 'cli')")
    conn.execute(
        "INSERT INTO requests (message_id, session_id, ts, model, cc_version)"
        " VALUES ('m', 's', ?, 'x', ?)",
        (t("07:30"), V),
    )
    conn.commit()
    conn.close()
    return path


def test_the_runs_are_indexed_by_start_time(db):
    names = {r["name"] for r in rows(db, "PRAGMA index_list(collector_runs)")}
    assert "collector_runs_started" in names  # the views look a run up by start time per row


# ------------------------------------------------------------------ speed


def test_the_view_stays_fast_on_a_realistic_volume(db):
    n_requests, n_passes = 3000, 300
    with Store(db) as store:
        facts = Facts(
            requests=[
                {
                    "message_id": f"m{i}",
                    "session_id": f"s{i % 40}",
                    "ts": iso(i * 0.5),
                    "model": "x",
                    "cc_version": V if i % 3 else V2,
                }  # fmt: skip
                for i in range(n_requests)
            ],
            sessions=[
                {"session_id": f"s{i}", "entrypoint": "cli" if i % 2 else "claude-desktop"}
                for i in range(40)
            ],
        )
        store.write_facts(facts)
        conn = store._conn
        conn.execute(
            "INSERT INTO collector_runs (started_at, alive_at, startup_flag_events, reconstructed)"
            " VALUES (?, ?, 0, 0)",
            (iso(-10), iso(n_requests)),
        )
        for k in range(n_passes):
            minute = 5 * k
            conn.execute(
                "INSERT INTO events (id, ts, source, key, old_json, new_json, attribution)"
                " VALUES (?, ?, 'flags', ?, '0', '1', 'server')",
                (k + 1, iso(minute), f"flags.k{k}"),
            )
            conn.execute(
                "INSERT INTO flag_writers (ts, watermark, status, kind, version, state_ts,"
                " changes) VALUES (?, ?, 'assigned', ?, ?, ?, 0)",
                (iso(minute), k + 1, "cli" if k % 2 else "desktop", V if k % 4 < 2 else V2,
                 iso(minute)),
            )  # fmt: skip
        conn.commit()
    best = float("inf")
    for _ in range(3):  # best of three: a noisy neighbour must not fail the build
        started = time.perf_counter()
        got = rows(db, "SELECT * FROM requests_flagged")
        best = min(best, time.perf_counter() - started)
    assert len(got) == n_requests
    assert best < 2.0
