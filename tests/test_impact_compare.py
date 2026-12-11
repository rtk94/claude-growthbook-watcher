"""`cgw impact` stage 2: stratified before/after comparison, session bootstrap, placebo verdicts.

ADR 0007, Decisions 3 to 5. Everything is synthetic. Requests inside one session are built with a
small fixed jitter, so every number here is exact and no test depends on a random draw.
"""

import statistics
from datetime import UTC, datetime, timedelta

from claude_growthbook_watcher.impact import (
    MIN_N,
    MIN_PLACEBOS,
    MIN_SESSIONS,
    Cell,
    Comparison,
    Metric,
    Sample,
    Stratum,
    _bootstrap,
    assess,
    compare,
)
from claude_growthbook_watcher.times import utc_iso

T0 = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
OUT = Metric("out")
TOOL = Metric("stop:tool_use", share=True)
FAST = {"resamples": 300}


def sessions(
    prefix,
    n_sessions,
    per_session,
    *,
    base,
    spread=0.0,
    model="m1",
    effort="high",
    subagent=False,
    start=T0,
    metric="out",
    jitter=1,
):
    """`n_sessions` sessions `spread` apart; each request jitters by -1, 0 or +1 times `jitter`."""
    out = []
    for s in range(n_sessions):
        level = base + spread * (s - (n_sessions - 1) / 2)
        for r in range(per_session):
            values = {metric: level + jitter * (r % 3 - 1)}
            out.append(Sample(f"{prefix}{s}", model, effort, subagent, utc_iso(start), values))
    return out


def cell(comparison, metric="out", model="m1"):
    (found,) = [c for c in comparison.cells if c.metric == metric and c.stratum.model == model]
    return found


def test_defaults_match_the_adr():
    assert (MIN_N, MIN_SESSIONS, MIN_PLACEBOS) == (30, 3, 9)


# --- strata ------------------------------------------------------------------------------------


def test_a_shift_that_is_only_a_model_mix_change_shows_no_delta_within_strata():
    before = sessions("b", 4, 10, base=100, model="small")
    after = sessions("a", 4, 10, base=100, model="small") + sessions(
        "x", 4, 10, base=1000, model="large"
    )
    result = compare(before, after, [OUT], **FAST)
    assert [c.stratum.model for c in result.cells] == ["small"]
    assert cell(result, model="small").delta == 0
    assert [s.stratum.model for s in result.insufficient] == ["large"]


def test_subagents_are_a_separate_stratum_from_main_agents():
    before = sessions("b", 4, 10, base=100) + sessions("sb", 4, 10, base=5, subagent=True)
    after = sessions("a", 4, 10, base=100) + sessions("sa", 4, 10, base=5, subagent=True)
    result = compare(before, after, [OUT], **FAST)
    assert sorted(c.stratum.subagent for c in result.cells) == [False, True]


def test_effort_none_is_its_own_stratum_beside_a_real_effort():
    none_before = sessions("nb", 4, 10, base=100, effort=None)
    none_after = sessions("na", 4, 10, base=140, effort=None)
    high_before = sessions("hb", 4, 10, base=500, effort="high")
    high_after = sessions("ha", 4, 10, base=500, effort="high")
    result = compare(none_before + high_before, none_after + high_after, [OUT], **FAST)
    assert {c.stratum.effort: c.delta for c in result.cells} == {None: 40, "high": 0}


# --- usable strata -----------------------------------------------------------------------------


def test_a_stratum_needs_min_n_requests_on_each_side():
    full = sessions("a", 3, 10, base=100)  # 30 requests
    short = sessions("b", 3, 10, base=100)[:-1]  # 29
    assert compare(short, full, [OUT], **FAST).cells == ()
    assert len(compare(full, full, [OUT], **FAST).cells) == 1


def test_min_n_can_be_changed():
    small = sessions("a", 3, 4, base=100)  # 12 requests
    assert compare(small, small, [OUT], **FAST).cells == ()
    assert len(compare(small, small, [OUT], min_n=12, **FAST).cells) == 1


def test_a_stratum_needs_min_sessions_on_each_side():
    one_long = sessions("a", 1, 90, base=100)
    three = sessions("b", MIN_SESSIONS, 30, base=100)
    result = compare(one_long, three, [OUT], **FAST)
    assert result.cells == ()
    (skipped,) = result.insufficient
    assert (skipped.sessions_before, skipped.sessions_after) == (1, MIN_SESSIONS)


def test_insufficient_strata_are_reported_with_their_counts_not_dropped():
    before = sessions("b", 5, 5, base=100)  # 25
    after = sessions("a", 8, 30, base=100)[:239]
    result = compare(before, after, [OUT], **FAST)
    (skipped,) = result.insufficient
    assert (skipped.n_before, skipped.n_after) == (25, 239)
    assert result.usable == ()


def test_a_stratum_seen_on_one_side_only_is_insufficient_with_a_zero_count():
    before = sessions("b", 4, 10, base=100, model="gone")
    after = sessions("a", 4, 10, base=100, model="new")
    result = compare(before, after, [OUT], **FAST)
    counts = {s.stratum.model: (s.n_before, s.n_after) for s in result.insufficient}
    assert counts == {"gone": (40, 0), "new": (0, 40)}


def test_usable_strata_carry_their_counts():
    result = compare(sessions("b", 4, 10, base=100), sessions("a", 5, 8, base=100), [OUT], **FAST)
    (u,) = result.usable
    assert (u.n_before, u.n_after, u.sessions_before, u.sessions_after) == (40, 40, 4, 5)


# --- the statistics ----------------------------------------------------------------------------


def test_delta_is_after_minus_before_in_medians():
    before = sessions("b", 6, 10, base=100, spread=4)
    after = sessions("a", 6, 10, base=150, spread=4)
    c = cell(compare(before, after, [OUT], **FAST))
    assert c.delta == 50
    assert (c.n_before, c.n_after) == (60, 60)


def test_a_planted_shift_has_an_interval_that_excludes_zero():
    before = sessions("b", 6, 10, base=100, spread=4)
    after = sessions("a", 6, 10, base=150, spread=4)
    c = cell(compare(before, after, [OUT], **FAST))
    assert 0 < c.lo <= c.delta <= c.hi


def test_no_shift_has_an_interval_that_contains_zero():
    same = sessions("b", 6, 10, base=100, spread=10)
    again = sessions("a", 6, 10, base=100, spread=10)
    c = cell(compare(same, again, [OUT], **FAST))
    assert c.delta == 0
    assert c.lo <= 0 <= c.hi


def test_requests_in_one_session_are_not_independent():
    # Three sessions per side, each flat at its own level: 90 requests a side, but only 3 draws.
    # A request-level bootstrap would call a +10 shift certain; resampling sessions must not.
    before = sessions("b", 3, 30, base=200, spread=100)
    after = sessions("a", 3, 30, base=210, spread=100)
    c = cell(compare(before, after, [OUT], **FAST))
    assert c.lo < 0 < c.hi


def test_a_share_metric_is_a_proportion_difference():
    def tool_share(prefix, n_tool):
        rows = sessions(prefix, 4, 10, base=0, metric=TOOL.name)
        for i, r in enumerate(rows):
            r.values[TOOL.name] = 1.0 if i % 10 < n_tool else 0.0
        return rows

    c = cell(compare(tool_share("b", 2), tool_share("a", 6), [TOOL], **FAST), TOOL.name)
    assert abs(c.delta - 0.4) < 1e-9
    assert c.lo > 0 and c.hi <= 1


def test_requests_without_a_value_are_skipped_for_that_metric_only():
    before = sessions("b", 4, 12, base=100)
    after = sessions("a", 4, 12, base=100)
    for r in after[:10]:
        r.values["out"] = None
    c = cell(compare(before, after, [OUT], **FAST))
    assert (c.n_before, c.n_after) == (48, 38)


def test_a_metric_with_too_few_values_on_a_side_gives_no_cell():
    before = sessions("b", 4, 10, base=100)
    after = sessions("a", 4, 10, base=100)
    for r in after[:11]:
        r.values["out"] = None  # 29 left
    assert compare(before, after, [OUT], **FAST).cells == ()


def test_the_same_seed_gives_the_same_interval_a_new_seed_may_not():
    before = sessions("b", 6, 10, base=100, spread=7)
    after = sessions("a", 6, 10, base=120, spread=3)
    one = compare(before, after, [OUT], seed=1, **FAST).cells
    again = compare(before, after, [OUT], seed=1, **FAST).cells
    assert one == again


def test_input_order_does_not_change_the_result():
    before = sessions("b", 6, 10, base=100, spread=7)
    after = sessions("a", 6, 10, base=120, spread=3)
    straight = compare(before, after, [OUT], **FAST)
    flipped = compare(before[::-1], after[::-1], [OUT], **FAST)
    assert straight == flipped


def test_after_requests_from_sessions_started_before_the_cutoff_can_be_dropped():
    cutoff = T0 + timedelta(hours=1)
    before = sessions("b", 4, 10, base=100)
    old = sessions("old", 4, 10, base=100, start=T0)
    new = sessions("new", 4, 10, base=300, start=cutoff + timedelta(minutes=1))
    kept = compare(before, old + new, [OUT], **FAST)
    assert cell(kept).n_after == 80
    only_new = compare(before, old + new, [OUT], after_started_after=utc_iso(cutoff), **FAST)
    assert (cell(only_new).n_after, cell(only_new).delta) == (40, 200)


def test_a_metric_recorded_in_too_few_sessions_gives_no_cell():
    before = sessions("b", 4, 20, base=100)
    after = sessions("a", 4, 20, base=100)
    for r in after:
        if r.session_id in ("a2", "a3"):
            r.values["out"] = None  # 40 values, but in only 2 sessions
    assert compare(before, after, [OUT], **FAST).cells == ()


def test_a_session_that_started_exactly_at_the_cutoff_is_kept():
    cutoff = utc_iso(T0)
    before = sessions("b", 4, 10, base=100)
    after = sessions("a", 4, 10, base=100, start=T0)
    result = compare(before, after, [OUT], after_started_after=cutoff, **FAST)
    assert cell(result).n_after == 40


def test_the_interval_is_the_2_5_to_97_5_percentile_of_the_resampled_differences():
    class Draws:
        """Stand-in rng: resample j of the after side is session j alone, so delta j is j."""

        def __init__(self):
            self.calls = 0

        def choices(self, ids, k):
            self.calls += 1
            if len(ids) == 1:
                return [ids[0]] * k
            return [ids[(self.calls // 2) % len(ids)]] * k

    before = {"s": [0.0]}
    after = {f"s{i:03d}": [float(i)] for i in range(100)}
    # `_bootstrap` draws the after side first, then the before side, for each resample.
    lo, hi, sd = _bootstrap(before, after, statistics.fmean, 100, Draws())
    assert (lo, hi) == (2, 97)
    assert sd == statistics.stdev(range(100))


def test_cells_carry_a_standardised_shift():
    shifted = cell(compare(*shifted_pair("r", 50), [OUT], **FAST))
    null = cell(compare(*null_pair("n"), [OUT], **FAST))
    assert null.z == 0
    assert shifted.z > 3


# --- verdicts ----------------------------------------------------------------------------------


def null_pair(tag, base=100, per=10):
    return (
        sessions(f"{tag}b", 6, per, base=base, spread=4),
        sessions(f"{tag}a", 6, per, base=base, spread=4),
    )


def shifted_pair(tag, by, base=100, per=10):
    return (
        sessions(f"{tag}b", 6, per, base=base, spread=4),
        sessions(f"{tag}a", 6, per, base=base + by, spread=4),
    )


def judge(before, after, pairs, metrics=(OUT,)):
    real = compare(before, after, list(metrics), **FAST)
    return assess(real, [compare(b, a, list(metrics), **FAST) for b, a in pairs])


def nulls(n, base=100):
    # Each placebo has a different request count: identical comparisons would count once.
    return [null_pair(f"p{i}", base, per=10 + i) for i in range(n)]


def test_a_shift_beyond_nine_null_placebos_is_shifted():
    verdict = judge(*shifted_pair("r", 50), nulls(MIN_PLACEBOS))
    assert verdict.verdict == "shifted"
    assert (verdict.placebo_groups, verdict.placebo_max) == (MIN_PLACEBOS, 0)
    assert [v.status for v in verdict.cells] == ["shifted"]


def test_a_downward_shift_is_shifted_too():
    verdict = judge(*shifted_pair("r", -50), nulls(MIN_PLACEBOS))
    assert verdict.verdict == "shifted"
    assert verdict.cells[0].cell.delta == -50


def test_with_fewer_placebos_than_needed_a_clear_shift_is_unchecked_not_shifted():
    verdict = judge(*shifted_pair("r", 50), nulls(MIN_PLACEBOS - 1))
    assert verdict.verdict == "unchecked"
    assert [v.status for v in verdict.cells] == ["unchecked"]


def test_with_no_placebos_a_clear_shift_is_unchecked():
    verdict = judge(*shifted_pair("r", 50), [])
    assert (verdict.verdict, verdict.placebo_groups, verdict.placebo_max) == ("unchecked", 0, None)


def test_a_shift_smaller_than_a_placebo_shift_is_no_evidence_whichever_way_it_went():
    for placebo_shift in (60, -60):
        placebos = [shifted_pair(f"p{i}", placebo_shift, per=10 + i) for i in range(MIN_PLACEBOS)]
        verdict = judge(*shifted_pair("r", 50), placebos)
        assert verdict.verdict == "no_evidence", placebo_shift


def test_one_big_placebo_among_null_ones_is_enough_to_beat_the_shift():
    placebos = nulls(MIN_PLACEBOS - 1) + [shifted_pair("big", 60)]
    assert judge(*shifted_pair("r", 50), placebos).verdict == "no_evidence"


def test_a_shift_equal_to_the_biggest_placebo_shift_is_no_evidence():
    placebos = [shifted_pair(f"p{i}", 50, per=10 + i) for i in range(MIN_PLACEBOS)]
    verdict = judge(*shifted_pair("r", 50), placebos)
    assert verdict.verdict == "no_evidence"
    assert verdict.placebo_max == verdict.cells[0].cell.z


def test_no_shift_is_no_evidence_even_without_placebos():
    assert judge(*null_pair("r"), []).verdict == "no_evidence"


def test_nothing_usable_is_insufficient():
    few = sessions("r", 5, 5, base=100)
    verdict = judge(few, few, nulls(MIN_PLACEBOS))
    assert (verdict.verdict, verdict.cells) == ("insufficient", ())


def test_usable_strata_but_no_metric_with_enough_values_is_insufficient():
    before = sessions("b", 4, 10, base=100)
    after = sessions("a", 4, 10, base=100)
    for r in after:
        r.values["out"] = None
    real = compare(before, after, [OUT], **FAST)
    assert real.usable and not real.cells
    assert assess(real, []).verdict == "insufficient"


def test_a_placebo_must_cover_every_cell_of_the_group_to_count():
    other_model = [
        (
            sessions(f"p{i}b", 6, 10, base=100, spread=4, model="m2"),
            sessions(f"p{i}a", 6, 10, base=900, spread=4, model="m2"),
        )
        for i in range(MIN_PLACEBOS)
    ]
    verdict = judge(*shifted_pair("r", 50), other_model)
    assert (verdict.verdict, verdict.placebo_groups) == ("unchecked", 0)


def test_a_placebo_with_an_insufficient_stratum_does_not_count():
    thin = (sessions("tb", 2, 5, base=100), sessions("ta", 2, 5, base=100))
    short = judge(*shifted_pair("r", 50), nulls(MIN_PLACEBOS - 1) + [thin])
    assert (short.verdict, short.placebo_groups) == ("unchecked", MIN_PLACEBOS - 1)
    enough = judge(*shifted_pair("r", 50), nulls(MIN_PLACEBOS) + [thin])
    assert (enough.verdict, enough.placebo_groups) == ("shifted", MIN_PLACEBOS)


def two_models(tag, m2_base, per=10):
    return sessions(f"{tag}1", 6, per, base=100, spread=4) + sessions(
        f"{tag}2", 6, per, base=m2_base, spread=1, model="m2"
    )


def test_one_shifted_cell_makes_the_group_shifted():
    placebos = [
        (two_models(f"p{i}b", 10, 10 + i), two_models(f"p{i}a", 10, 10 + i))
        for i in range(MIN_PLACEBOS)
    ]
    verdict = judge(two_models("rb", 10), two_models("ra", 90), placebos)
    assert verdict.verdict == "shifted"
    assert {v.cell.stratum.model: v.status for v in verdict.cells} == {
        "m1": "no_evidence",
        "m2": "shifted",
    }


# --- many cells --------------------------------------------------------------------------------

STRATA = [Stratum(f"model{i}", "high", False) for i in range(6)]
METRICS = [f"metric{i}" for i in range(6)]


def fake_comparison(z_of, clear=(), n=40, sessions_before=6, sessions_after=6):
    """A comparison over every stratum and metric, with the given z per cell (default 0.5)."""
    cells = []
    for s in STRATA:
        for m in METRICS:
            z = z_of.get((s, m), 0.5)
            lo, hi = (1.0, 5.0) if (s, m) in clear else (-1.0, 1.0)
            cells.append(Cell(s, m, n, n, sessions_before, sessions_after, 3.0, lo, hi, z))
    return Comparison((), (), tuple(cells))


def distinct(k, **kw):
    return [fake_comparison({}, n=40 + i, **kw) for i in range(k)]


def test_a_lucky_cell_among_many_does_not_make_a_group_shifted():
    # The real group has one cell that looks clear (z 3). Each placebo, over the same 36 cells,
    # also has some cell that reaches 5, as pure noise does. Judged cell against its own placebo
    # counterpart (0.5) it would pass; judged as a group it must not.
    lucky = (STRATA[2], METRICS[3])
    real = fake_comparison({lucky: 3.0}, clear={lucky})
    placebos = [
        fake_comparison({(STRATA[i % 6], METRICS[(i + 1) % 6]): 5.0}, n=40 + i) for i in range(9)
    ]
    verdict = assess(real, placebos)
    assert verdict.placebo_max == 5.0
    assert verdict.verdict == "no_evidence"


def test_a_cell_beyond_every_placebo_cell_in_the_group_is_shifted():
    big = (STRATA[1], METRICS[4])
    real = fake_comparison({big: 9.0}, clear={big})
    placebos = [
        fake_comparison({(STRATA[i % 6], METRICS[(i + 1) % 6]): 5.0}, n=40 + i) for i in range(9)
    ]
    verdict = assess(real, placebos)
    assert verdict.verdict == "shifted"
    assert [v.cell for v in verdict.cells if v.status == "shifted"] == [
        c for c in real.cells if (c.stratum, c.metric) == big
    ]


def test_a_cell_beyond_the_placebos_but_with_an_interval_over_zero_is_not_shifted():
    big = (STRATA[1], METRICS[4])
    real = fake_comparison({big: 9.0})  # z large, interval (-1, 1)
    assert assess(real, distinct(9)).verdict == "no_evidence"


def test_a_placebo_missing_any_cell_of_the_group_is_not_counted():
    big = (STRATA[1], METRICS[4])
    real = fake_comparison({big: 9.0}, clear={big})
    partial = Comparison((), (), fake_comparison({}).cells[:-1])
    verdict = assess(real, distinct(8) + [partial])
    assert (verdict.verdict, verdict.placebo_groups) == ("unchecked", 8)


def test_placebo_cells_outside_the_groups_own_cells_are_ignored():
    only = (STRATA[0], METRICS[0])
    real = Comparison(
        (),
        (),
        tuple(
            c
            for c in fake_comparison({only: 3.0}, clear={only}).cells
            if (c.stratum, c.metric) == only
        ),
    )
    verdict = assess(
        real, [fake_comparison({(STRATA[3], METRICS[3]): 9.0}, n=40 + i) for i in range(9)]
    )
    assert (verdict.verdict, verdict.placebo_max) == ("shifted", 0.5)


def flat_pair(tag, by, per=10):
    """Every session identical: the bootstrap has no spread at all (sd 0)."""
    return (
        sessions(f"{tag}b", 6, per, base=100, spread=0),
        sessions(f"{tag}a", 6, per, base=100 + by, spread=0),
    )


def test_a_shift_with_no_bootstrap_spread_is_infinitely_standardised():
    placebos = [flat_pair(f"p{i}", 0, per=10 + i) for i in range(MIN_PLACEBOS)]
    verdict = judge(*flat_pair("r", 50), placebos)
    assert verdict.cells[0].cell.z == float("inf")
    assert verdict.verdict == "shifted"


def test_a_placebo_with_no_change_and_no_spread_does_not_veto():
    placebos = [flat_pair(f"p{i}", 0, per=10 + i) for i in range(MIN_PLACEBOS)]
    assert all(c.z == 0 for p in placebos for c in compare(*p, [OUT], **FAST).cells)
    assert judge(*shifted_pair("r", 50), placebos).verdict == "shifted"


def two_units(tag, a_after, b_after, per=10):
    """Metric `a` is in thousands with wide spread; `b` is a share-sized number with a tight one."""
    a = lambda base, role: sessions(f"{tag}{role}", 6, per, base=base, spread=60, metric="a")  # noqa: E731
    b = lambda base, role: sessions(  # noqa: E731
        f"{tag}{role}", 6, per, base=base, spread=0.02, metric="b", jitter=0.01
    )

    def merged(a_base, b_base, role):
        rows = a(a_base, role)
        for r, extra in zip(rows, b(b_base, role), strict=True):
            r.values["b"] = extra.values["b"]
        return rows

    return merged(1000, 0.5, "b"), merged(a_after, b_after, "a")


def test_cells_are_compared_on_a_standardised_scale_not_in_their_own_units():
    metrics = (Metric("a"), Metric("b"))
    # Placebos drift 15 in the thousands-scale metric; the real change moves the small one by 0.3.
    placebos = [two_units(f"p{i}", 1015, 0.5, per=10 + i) for i in range(MIN_PLACEBOS)]
    verdict = judge(*two_units("r", 1000, 0.8), placebos, metrics)
    assert verdict.placebo_max < 3
    assert verdict.verdict == "shifted"
    assert [v.cell.metric for v in verdict.cells if v.status == "shifted"] == ["b"]


# --- placebos that do not resemble the real comparison -----------------------------------------


BIG = (STRATA[0], METRICS[0])


def test_placebos_with_more_sessions_than_the_real_group_are_not_counted():
    real = fake_comparison({BIG: 9.0}, clear={BIG})  # 6 sessions a side
    verdict = assess(real, distinct(MIN_PLACEBOS, sessions_before=7, sessions_after=7))
    assert (verdict.verdict, verdict.placebo_groups) == ("unchecked", 0)


def test_placebos_with_fewer_or_equal_sessions_are_counted():
    real = fake_comparison({BIG: 9.0}, clear={BIG})
    placebos = distinct(MIN_PLACEBOS - 3) + [
        fake_comparison({}, n=60 + i, sessions_before=4, sessions_after=3) for i in range(3)
    ]
    verdict = assess(real, placebos)
    assert (verdict.verdict, verdict.placebo_groups) == ("shifted", MIN_PLACEBOS)


def test_one_side_having_more_sessions_is_enough_to_exclude_a_placebo():
    real = fake_comparison({BIG: 9.0}, clear={BIG})
    for before, after in ((7, 6), (6, 7)):
        placebos = distinct(MIN_PLACEBOS, sessions_before=before, sessions_after=after)
        assert assess(real, placebos).placebo_groups == 0


def test_identical_placebo_comparisons_count_once():
    real = fake_comparison({BIG: 9.0}, clear={BIG})
    verdict = assess(real, [fake_comparison({})] * MIN_PLACEBOS)
    assert (verdict.verdict, verdict.placebo_groups) == ("unchecked", 1)
