"""`cgw impact` stage 3: analyse the database group by group, render it, and the command.

ADR 0007 Decisions 2, 5 and 6. With the seeded log, one real change (minute 150) has two states
around it, and its placebo candidates are those very states, so no placebo is offered: the best a
clear shift can be is `unchecked`. That is the live situation too.
"""

import pytest
from test_impact_data import build, iso, req

from claude_growthbook_watcher import cli
from claude_growthbook_watcher.cli import main
from claude_growthbook_watcher.impact_report import analyse, render
from claude_growthbook_watcher.store import Store

FAST = {"resamples": 100, "placebo_resamples": 50}


def population(shift=0.0, per_side=40):
    """Requests in both states, spread over four sessions with their own output level."""
    rows = []
    for j in range(per_side):
        for minute, extra in ((35 + 2.5 * j, 0.0), (152 + 3 * j, shift)):
            session = f"s{j % 4 + 1}"
            level = 100 + 5 * (j % 4) + extra + (j % 3 - 1)
            rows.append(req(f"{session}-{minute}", minute, session=session, output_tokens=level))
    return rows


def run(db, **kw):
    with Store(db, read_only=True) as store:
        return analyse(store, **FAST, **kw)


@pytest.fixture
def db(tmp_path):
    return tmp_path / "cgw.db"


def test_no_server_changes_means_no_results(tmp_path):
    empty = tmp_path / "empty.db"
    Store(empty).close()
    assert run(empty) == []


def test_no_shift_is_no_evidence_and_the_counts_are_reported(db):
    build(db, population(0))
    (result,) = run(db)
    assert result.verdict == "no_evidence"
    assert (result.before.n, result.before.sessions) == (40, 4)
    assert (result.after.n, result.after.sessions) == (40, 4)
    assert result.suspect == ()
    assert (result.placebos_offered, result.assessment.placebo_groups) == (0, 0)


def test_a_clear_shift_with_no_placebos_is_unchecked_never_shifted(db):
    build(db, population(100))
    (result,) = run(db)
    assert result.verdict == "unchecked"
    shifted = [c for c in result.assessment.cells if c.cell.metric == "output_tokens"]
    assert shifted[0].cell.delta == pytest.approx(100, abs=2)


def test_too_few_requests_is_insufficient(db):
    build(db, population(100, per_side=5))
    (result,) = run(db)
    assert result.verdict == "insufficient"
    assert (result.before.n, result.after.n) == (5, 5)


def test_a_change_with_no_requests_after_it_is_insufficient_not_an_error(db):
    build(db, [r for r in population(0) if r["ts"] < iso(150)])
    (result,) = run(db)
    assert result.verdict == "insufficient"
    assert result.after.n == 0


def test_a_large_group_is_suspect_and_not_compared_by_default(db):
    build(db, population(100), big=20)
    (result,) = run(db)
    assert (result.verdict, result.suspect) == ("suspect", ("size",))
    assert result.comparison is None and result.assessment is None
    assert result.before.n == 40  # its counts are still shown


def test_include_suspect_runs_the_comparison_anyway(db):
    build(db, population(100), big=20)
    (result,) = run(db, include_suspect=True)
    assert result.suspect == ("size",)
    assert result.verdict == "unchecked"


def test_new_sessions_only_drops_after_requests_from_sessions_started_before_the_change(db):
    build(db, population(100))
    (result,) = run(db, new_sessions_only=True)
    assert result.after.n == 0  # every session started before minute 150
    assert result.verdict == "insufficient"


def test_filters_by_key_since_and_kind(db):
    build(db, population(0))
    assert len(run(db, key_glob="flags.kn*")) == 1
    assert run(db, key_glob="flags.nothing*") == []
    assert len(run(db, since=iso(100))) == 1
    assert run(db, since=iso(200)) == []
    assert run(db, kind="desktop") == []


def test_since_does_not_hide_the_neighbour_that_makes_a_group_suspect(db):
    # Suspect is judged over every group of the kind; --since only chooses which to show.
    build(db, population(0), big=20)
    (result,) = run(db, since=iso(100))
    assert result.suspect == ("size",)


# --- rendering ---------------------------------------------------------------------------------


def test_render_says_it_is_observational_and_summarises(db):
    build(db, population(0))
    text = "\n".join(render(run(db)))
    assert "observational" in text.lower()
    assert "cli 2.1.341" in text
    assert "1 key" in text
    assert "no_evidence" in text
    assert "before 40 req / 4 sess" in text and "after 40 req / 4 sess" in text
    assert "1 group: 1 no_evidence" in text


def test_render_names_why_a_group_is_suspect(db):
    build(db, population(0), big=20)
    assert "suspect (size)" in "\n".join(render(run(db)))


def test_render_with_nothing_says_so():
    assert "no server changes" in "\n".join(render([])).lower()


def test_verbose_lists_keys_cells_and_placebo_counts(db):
    build(db, population(100))
    text = "\n".join(render(run(db), verbose=True))
    assert "flags.knob" in text
    assert "output_tokens" in text
    assert "placebos: 0 counted of 0 offered" in text
    assert "need 9" in text


def test_the_default_view_leaves_the_detail_out(db):
    build(db, population(100))
    text = "\n".join(render(run(db)))
    assert "flags.knob" not in text and "placebos:" not in text


# --- the command -------------------------------------------------------------------------------


@pytest.fixture
def env(db, monkeypatch):
    monkeypatch.setenv("CGW_DB", str(db))
    return db


def cgw(capsys, *args):
    capsys.readouterr()
    rc = main(["impact", *args])
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_the_command_reports_a_missing_database_and_does_not_create_it(env, capsys):
    rc, out, err = cgw(capsys)
    assert rc == 1 and "no database" in err and not env.exists()


def test_the_command_prints_the_results(env, capsys):
    build(env, population(0))
    rc, out, err = cgw(capsys, "--min-n", "30")
    assert rc == 0 and "cli 2.1.341" in out and "no_evidence" in out


def test_the_command_rejects_an_unreadable_since(env, capsys):
    build(env, population(0))
    rc, out, err = cgw(capsys, "--since", "whenever")
    assert rc == 2 and "whenever" in err


def test_the_command_rejects_a_non_positive_min_n(env, capsys):
    with pytest.raises(SystemExit):
        main(["impact", "--min-n", "0"])


def test_the_command_says_when_filters_match_nothing(env, capsys):
    build(env, population(0))
    rc, out, err = cgw(capsys, "--key", "flags.nothing*")
    assert rc == 0 and "no server changes" in out.lower()


# --- scope and edges ---------------------------------------------------------------------------


def test_since_keeps_the_reversal_partner_that_lies_before_it(db):
    # The change at minute 330 undoes the one at 150 (3 shared keys). --since hides the first
    # group, but the second must still be marked from the pair.
    build(db, population(0), big=2, tail="undo")
    both = run(db)
    assert [r.suspect for r in both] == [("reversal",), ("reversal",)]
    (late,) = run(db, since=iso(200))
    assert late.suspect == ("reversal",)


def test_a_group_exactly_at_since_is_shown(db):
    build(db, population(0))
    assert len(run(db, since=iso(150))) == 1
    assert run(db, since=iso(150.001)) == []


def test_a_session_that_starts_exactly_at_the_change_is_new(db):
    rows = population(100) + [req("late", 150, session="n1")]
    build(db, rows)
    (result,) = run(db, new_sessions_only=True)
    assert result.after.n == 1  # only n1: every other session started before minute 150


# --- placebos in analyse -----------------------------------------------------------------------


def three_states(placebo_sessions="old"):
    """Three cli states: S0 [30, 150), S1 [150, 330), S2 [330, ...), with no-change passes at 90
    (in S0), and 390 and 450 (in S2).

    S0 jumps from 100 to 300 at minute 90, so a split there looks like a big shift; S1 and S2
    are flat. S2 is always served by sessions m1 to m4, which start after the change at 330, so
    that the second change stays comparable under --new-sessions-only. In S0, `placebo_sessions`
    chooses who serves the half after minute 90: the old sessions, or n1 to n4, which start
    there.
    """
    rows = []

    def add(tag, minutes, level, sessions):
        for j, minute in enumerate(minutes):
            sid = sessions[j % 4]
            tokens = level(minute) + 5 * (j % 4) + (j % 3 - 1)
            rows.append(req(f"{tag}{j}", minute, session=sid, output_tokens=tokens))

    old = ["s1", "s2", "s3", "s4"]
    late = ["n1", "n2", "n3", "n4"] if placebo_sessions == "late" else old
    s0 = [35 + 2.75 * j for j in range(40)]
    add("a", [m for m in s0 if m < 90], lambda m: 100, old)
    add("b", [m for m in s0 if m >= 90], lambda m: 300, late)
    add("c", [155 + 4 * j for j in range(40)], lambda m: 100, old)
    add("d", [335 + 2.8 * j for j in range(40)], lambda m: 100, ["m1", "m2", "m3", "m4"])
    return rows


def two_changes(db, placebo_sessions="old"):
    build(db, three_states(placebo_sessions), tail="second")


def test_each_change_is_judged_against_placebos_from_other_states(db):
    two_changes(db)
    first, second = run(db, min_n=8)
    assert (first.placebos_offered, second.placebos_offered) == (1, 1)
    # The first change is judged against state 2 (flat), the second against state 0 (a jump).
    assert first.assessment.placebo_max < 2
    assert second.assessment.placebo_max > 5


def test_a_placebo_is_computed_with_the_same_min_n_as_the_real_comparison(db):
    two_changes(db)
    (_, strict), (_, relaxed) = (
        [r.assessment.placebo_groups for r in run(db, min_n=n)] for n in (30, 8)
    )
    assert (strict, relaxed) == (0, 1)  # the halves of a state have about 20 requests each


def test_new_sessions_only_drops_old_sessions_from_the_placebo_after_half_too(db):
    two_changes(db, "old")
    kept = run(db, min_n=8)[1]
    only_new = run(db, min_n=8, new_sessions_only=True)[1]
    assert kept.assessment.placebo_groups == 1
    assert only_new.before.n > 0 and only_new.after.n > 0  # the real comparison still stands
    assert only_new.assessment.placebo_groups == 0


def test_a_placebo_session_counts_as_new_if_it_started_after_the_split_not_the_change(db):
    two_changes(db, "late")  # after minute 90 in state 0, sessions n1 to n4 start
    only_new = run(db, min_n=8, new_sessions_only=True)[1]
    assert only_new.assessment.placebo_groups == 1


# --- the command's options ---------------------------------------------------------------------


def test_the_command_takes_the_client_kind(env, capsys):
    build(env, population(0))
    assert "no server changes" in cgw(capsys, "--kind", "desktop")[1].lower()


def test_the_command_can_include_suspect_groups(env, capsys):
    build(env, population(100), big=20)
    assert "suspect (size)" in cgw(capsys)[1]
    out = cgw(capsys, "--include-suspect")[1]
    assert "suspect (" not in out and "unchecked" in out


def test_the_command_can_restrict_to_new_sessions(env, capsys):
    build(env, population(100))
    assert "after 40 req / 4 sess" in cgw(capsys)[1]
    assert "after 0 req / 0 sess" in cgw(capsys, "--new-sessions-only")[1]


def test_the_command_refuses_an_older_schema_than_it_reads(env, capsys, monkeypatch):
    build(env, population(0))
    monkeypatch.setattr(cli, "SCHEMA_VERSION", 99)
    rc, out, err = cgw(capsys)
    assert rc == 1 and "schema version" in err
