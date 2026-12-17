"""Per-client flag state: name each pass's writer profile (ADR 0006, stage 1).

Everything here is synthetic: tests pass their own ``signature=`` with invented key names.
"""

from datetime import UTC, datetime, timedelta

import pytest

from claude_growthbook_watcher.clients import Client
from claude_growthbook_watcher.diff import MISSING, diff_states
from claude_growthbook_watcher.times import utc_iso
from claude_growthbook_watcher.writers import (
    ABSENT,
    ENTRYPOINT_KINDS,
    FLAP_WINDOW,
    HEADLESS_SIGNATURE,
    LAUNCH_WINDOW,
    NEAREST_MARGIN,
    PRESENT,
    RECENT_PROFILE,
    SIGNATURE,
    Activity,
    FlagPass,
    KindVote,
    ProfileChange,
    SessionStart,
    SignatureKey,
    assign_writers,
    resolve_version,
    tracked,
    vote_kind,
)

T0 = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
V = "2.1.341"
V2 = "2.1.345"
MIN = timedelta(minutes=1)
HOUR = timedelta(hours=1)

SIG = tuple(SignatureKey(f"flags.sig_{i:02d}", "c", "d") for i in range(12))


# --- helpers -------------------------------------------------------------------------------------


def sig_state(cli: int, desktop: int, n: int = 12) -> dict:
    """``cli`` keys matching the CLI, the next ``desktop`` matching Desktop, the rest missing."""
    state = {}
    for i, entry in enumerate(SIG[:n]):
        if i < cli:
            state[entry.key] = "c"
        elif i < cli + desktop:
            state[entry.key] = "d"
    return state


def cset(**extra) -> dict:
    return {**sig_state(12, 0), "flags.only_c": 1, **extra}


def dset(**extra) -> dict:
    return {**sig_state(0, 12), "flags.only_d": 1, **extra}


def build(entries):
    """``[(datetime, state[, clients])]`` -> ``(baseline_ts, baseline, passes)``.

    Passes diff adjacent cache states, as the stored events do, and carry a running watermark."""
    t0, base = entries[0][:2]
    cache, wm, passes = dict(base), 0, []
    for ts, state, *rest in entries[1:]:
        changes = diff_states(cache, state)
        assert changes, "a pass needs at least one event"
        wm += len(changes)
        passes.append(FlagPass(utc_iso(ts), wm, changes, rest[0] if rest else None))
        cache = state
    return utc_iso(t0), base, passes


def run(entries, *, sessions=(), activity=None, signature=SIG):
    if activity is None:
        activity = [Activity("cli", T0 - HOUR, V), Activity("desktop", T0 - HOUR, V)]
    baseline_ts, baseline, passes = build(entries)
    out = assign_writers(
        baseline_ts,
        baseline,
        passes,
        sessions=list(sessions),
        activity=list(activity),
        signature=signature,
    )
    assert len(out) == len(passes) + 1
    assert [w.ts for w in out] == [baseline_ts, *[p.ts for p in passes]]
    return out


def server(key, old, new):
    return ProfileChange(key, old, new, "server")


# --- constants and the signature table -----------------------------------------------------------


class TestConstants:
    def test_windows_and_margin(self):
        assert (
            timedelta(minutes=5),
            timedelta(minutes=10),
            timedelta(hours=24),
        ) == (LAUNCH_WINDOW, FLAP_WINDOW, RECENT_PROFILE)
        assert NEAREST_MARGIN == 2

    def test_entrypoints_map_to_kinds(self):
        assert dict(ENTRYPOINT_KINDS) == {
            "cli": "cli",
            "claude-desktop": "desktop",
            "sdk-cli": "headless",
        }

    def test_present_and_absent_are_distinct_sentinels(self):
        assert PRESENT is not ABSENT
        assert PRESENT != ABSENT


class TestSignatureTable:
    def test_twelve_entries_one_per_distinct_flag(self):
        assert len(SIGNATURE) == 12
        assert all(isinstance(e, SignatureKey) for e in SIGNATURE)
        flags = {e.key.split(".")[1] for e in SIGNATURE}
        assert len(flags) == 12
        assert len({e.key for e in SIGNATURE}) == 12

    def test_keys_are_flags_or_experiments_and_never_velvet_hammer(self):
        for entry in SIGNATURE:
            assert entry.key.startswith(("flags.", "experiment."))
            assert "velvet_hammer" not in entry.key

    def test_every_entry_tells_the_kinds_apart(self):
        assert all(e.cli != e.desktop for e in SIGNATURE)


# --- tracked -------------------------------------------------------------------------------------


class TestTracked:
    def test_keeps_flags_and_experiment_only(self):
        state = {
            "flags.a": 1,
            "experiment.b.experimentId": "x",
            "unpin.c": True,
            "meta.mirror_diverged": False,
            "flagsx.d": 1,
        }
        assert tracked(state) == {"flags.a": 1, "experiment.b.experimentId": "x"}

    def test_empty(self):
        assert tracked({}) == {}


# --- votes ---------------------------------------------------------------------------------------


class TestVoteKind:
    @pytest.mark.parametrize(
        ("cli", "desktop", "kind"),
        [
            (12, 0, "cli"),
            (0, 12, "desktop"),
            (10, 2, "cli"),  # the other kind may have floor(12/6) = 2 votes
            (2, 10, "desktop"),
            (9, 3, None),
            (3, 9, None),
            (8, 0, "cli"),  # 8 = ceil(2*12/3) wins even with 4 keys missing
            (0, 8, "desktop"),
            (7, 0, None),  # one short of the threshold
            (0, 7, None),
            (8, 2, "cli"),
            (8, 3, None),  # 3 other-kind votes is one too many
            (0, 0, None),
            (6, 6, None),
        ],
    )
    def test_thresholds(self, cli, desktop, kind):
        vote = vote_kind(sig_state(cli, desktop), SIG)
        assert isinstance(vote, KindVote)
        assert vote.kind == kind
        assert dict(vote.votes) == {"cli": cli, "desktop": desktop}

    @pytest.mark.parametrize(
        ("cli", "desktop", "kind"),
        [(6, 0, "cli"), (4, 1, "cli"), (4, 2, None), (3, 0, None), (0, 4, "desktop")],
    )
    def test_thresholds_follow_the_table_size(self, cli, desktop, kind):
        # n = 6: wins with ceil(2*6/3) = 4, other kind at most floor(6/6) = 1
        sig = SIG[:6]
        assert vote_kind(sig_state(cli, desktop, n=6), sig).kind == kind

    @pytest.mark.parametrize(
        ("n", "cli", "desktop", "kind"),
        [
            # n = 10: ceil(20/3) = 7, where floor would accept 6; other kind at most 1
            (10, 7, 0, "cli"),
            (10, 6, 0, None),
            (10, 7, 1, "cli"),
            (10, 7, 2, None),
            # n = 7: ceil(14/3) = 5, where floor would accept 4; other kind at most 1
            (7, 5, 1, "cli"),
            (7, 4, 0, None),
            (7, 5, 2, None),
        ],
    )
    def test_the_threshold_rounds_up(self, n, cli, desktop, kind):
        assert vote_kind(sig_state(cli, desktop, n=n), SIG[:n]).kind == kind

    def test_all_signature_keys_missing_is_ambiguous(self):
        vote = vote_kind({"flags.unrelated": 1}, SIG)
        assert vote.kind is None
        assert dict(vote.votes) == {"cli": 0, "desktop": 0}

    def test_zero_is_not_false(self):
        sig = tuple(SignatureKey(f"flags.b{i}", False, True) for i in range(12))
        zeros = {e.key: 0 for e in sig}
        assert vote_kind(zeros, sig).kind is None
        assert dict(vote_kind(zeros, sig).votes) == {"cli": 0, "desktop": 0}
        falses = {e.key: False for e in sig}
        assert vote_kind(falses, sig).kind == "cli"
        ones = {e.key: 1 for e in sig}
        assert vote_kind(ones, sig).kind is None

    def test_present_and_absent_expectations(self):
        sig = tuple(SignatureKey(f"flags.p{i}", PRESENT, ABSENT) for i in range(6))
        everything = {e.key: v for e, v in zip(sig, [False, None, 0, "", {}, []], strict=True)}
        assert vote_kind(everything, sig).kind == "cli"  # false/null/empty are present
        assert vote_kind({}, sig).kind == "desktop"

    def test_only_signature_keys_count(self):
        state = {**sig_state(12, 0), **{f"flags.other{i}": "d" for i in range(30)}}
        assert vote_kind(state, SIG).kind == "cli"

    def test_a_value_matching_neither_expectation_is_no_vote(self):
        state = {**sig_state(8, 0), SIG[8].key: "something else"}
        assert dict(vote_kind(state, SIG).votes) == {"cli": 8, "desktop": 0}


# --- headless runs (issue #47) -------------------------------------------------------------------


def headless_keys(n: int) -> dict:
    """A state matching exactly ``n`` entries of the headless signature (an ABSENT entry first,
    which an otherwise empty state always matches)."""
    state = {k: "other" for k, want in HEADLESS_SIGNATURE.items() if want is ABSENT}
    for key in sorted(HEADLESS_SIGNATURE, key=lambda k: HEADLESS_SIGNATURE[k] is not ABSENT)[:n]:
        if HEADLESS_SIGNATURE[key] is ABSENT:
            del state[key]
        else:
            state[key] = HEADLESS_SIGNATURE[key]
    return state


def real_state(kind: str, **extra) -> dict:
    """A cache state as the real signatures describe ``kind``. A headless set also satisfies most
    of the Desktop column, as observed: 2 votes for the CLI and 9 for Desktop."""
    state: dict = {}
    for entry in SIGNATURE:
        want = entry.cli if kind == "cli" else entry.desktop
        if want is not ABSENT:
            state[entry.key] = True if want is PRESENT else want
    for key, want in HEADLESS_SIGNATURE.items():
        if kind == "headless":
            state.pop(key, None)
            if want is not ABSENT:
                state[key] = want
        elif want is False:
            state[key] = True
    return state | extra


#: The signature keys of a real headless pass (2.1.351, 2026-12-17), written out: a fixture built
#: from HEADLESS_SIGNATURE could not notice a wrong value in it.
OBSERVED_HEADLESS = {
    "flags.bot_protected_tengu_velvet_harbor": True,
    "flags.tengu_cobalt_plinth_whin": False,
    "flags.tengu_drifting_valley": False,
    "flags.tengu_encapsulated_sphinx": False,
    "flags.tengu_joyful_otter": False,
    "flags.tengu_lantern_spool": False,
    "flags.tengu_mossy_lake": "off",
    "flags.tengu_nifty_lemur.enabled": False,
    "flags.tengu_quiet_dolphin": False,
    "flags.tengu_sepia_moth": False,
    "flags.tengu_sunny_locket.mode": "off",
    "flags.tengu_swirling_spark": "off",
    "flags.tengu_toasty_breeze.enabled": False,
    "flags.tengu_virtual_gosling": False,
    "flags.tengu_wiggly_crystal": False,
    "flags.tengu_wobbly_petal.sdkHosts": True,
}


class TestHeadless:
    def test_an_observed_headless_set_matches_the_whole_signature(self):
        vote = vote_kind(OBSERVED_HEADLESS)
        assert vote.kind == "headless"
        assert dict(vote.votes) == {"cli": 2, "desktop": 9, "headless": 11}

    def test_the_signature_has_eleven_tracked_keys(self):
        assert len(HEADLESS_SIGNATURE) == 11
        assert all(k.startswith(("flags.", "experiment.")) for k in HEADLESS_SIGNATURE)
        assert not any("velvet_hammer" in k for k in HEADLESS_SIGNATURE)

    @pytest.mark.parametrize("kind", ["cli", "desktop", "headless"])
    def test_each_real_set_reads_as_its_own_kind(self, kind):
        assert vote_kind(real_state(kind)).kind == kind

    def test_a_headless_set_looks_like_desktop_to_the_two_kind_table(self):
        votes = vote_kind(real_state("headless")).votes
        assert dict(votes) == {"cli": 2, "desktop": 9, "headless": 11}  # why #47 happened

    @pytest.mark.parametrize(
        ("matched", "kind"),
        [(11, "headless"), (9, "headless"), (8, None), (4, None), (3, "desktop"), (0, "desktop")],
    )
    def test_a_partial_match_is_ambiguous_not_desktop(self, matched, kind):
        # A decaying signature must fail loudly, not fall back to calling the pass Desktop's.
        state = {**sig_state(0, 12), **headless_keys(matched)}
        assert vote_kind(state, SIG).kind == kind

    @pytest.mark.parametrize(
        ("matched", "kind"), [(11, None), (9, None), (8, "cli"), (4, "cli"), (2, "cli")]
    )
    def test_a_clear_cli_set_stays_the_clis_unless_the_headless_table_is_sure(self, matched, kind):
        # The CLI matches 2 of the 11 as it is: two more flags rolled out must not lose it.
        state = {**sig_state(12, 0), **headless_keys(matched)}
        assert vote_kind(state, SIG).kind == kind

    @pytest.mark.parametrize(
        ("starts", "version"),
        [
            ([(-0.5, V)], V),  # the prompt is logged before the pass: 5 of 7 observed
            ([(3.1, V)], V),
            ([(-0.1, V), (22.6, V2)], V),  # the next run is not this pass's writer
            ([(-23.2, V2), (-0.1, V), (22.6, V2)], V),
            ([(-4, V2), (1, V)], V),  # two runs at once: the nearest
            ([(-1, V), (6, V2)], V),  # nearest, not latest
            ([(-10, V)], V),
            ([(10, V)], V),
            ([(-10.1, V)], None),
            ([(10.1, V)], None),
        ],
    )
    def test_the_writer_is_the_run_that_started_nearest_the_pass(self, starts, version):
        out = run(
            [(T0, real_state("cli")), (T0 + HOUR, real_state("headless"))],
            sessions=[
                SessionStart("headless", T0 + HOUR + timedelta(seconds=s), v) for s, v in starts
            ],
            signature=SIGNATURE,
        )
        assert (out[1].kind, out[1].version) == ("headless", version)
        assert out[1].how == ("launch" if version else None)

    def test_an_interactive_launch_still_only_counts_after_the_pass(self):
        # Its first record is the user's first prompt, so a session already under way did not
        # just launch.
        out = run(
            [(T0, real_state("desktop")), (T0 + HOUR, real_state("cli"))],
            sessions=[SessionStart("cli", T0 + HOUR - timedelta(seconds=1), V2)],
            signature=SIGNATURE,
        )
        assert out[1].how != "launch"

    def test_a_headless_pass_between_two_desktop_passes_changes_neither_timeline(self):
        desktop = real_state("desktop", **{"flags.knob": 1})
        out = run(
            [
                (T0, desktop),
                (T0 + HOUR, real_state("headless", **{"flags.knob": 2})),
                (T0 + 2 * HOUR, desktop),
            ],
            sessions=[SessionStart("headless", T0 + HOUR + timedelta(seconds=2), V2)],
            signature=SIGNATURE,
        )
        assert [(w.status, w.kind, w.version, w.how) for w in out] == [
            ("assigned", "desktop", V, "only"),
            ("assigned", "headless", V2, "launch"),
            ("assigned", "desktop", V, "only"),
        ]
        assert out[1].changes is None  # the first pass of its own profile
        assert out[2].changes == ()
        assert out[1].votes == "cli=2 desktop=9 headless=11"
        assert out[0].votes == "cli=0 desktop=12"

    def test_two_headless_passes_report_what_the_server_changed_between_them(self):
        out = run(
            [
                (T0, real_state("cli")),
                (T0 + HOUR, real_state("headless", **{"flags.knob": 1})),
                (T0 + 2 * HOUR, real_state("cli")),
                (T0 + 3 * HOUR, real_state("headless", **{"flags.knob": 2})),
            ],
            sessions=[
                SessionStart("headless", T0 + HOUR + timedelta(seconds=2), V),
                SessionStart("headless", T0 + 3 * HOUR + timedelta(seconds=2), V),
            ],
            signature=SIGNATURE,
        )
        assert out[3].changes == (server("flags.knob", 1, 2),)
        assert out[2].changes == ()


# --- resolve_version -----------------------------------------------------------------------------

T = T0 + 5 * HOUR


def res(kind="cli", *, post=None, clients=None, launches=(), activity=(), last_version=None,
        last_pass=None, profiles=None):  # fmt: skip
    return resolve_version(
        kind,
        T,
        post if post is not None else {},
        clients=clients,
        launches=list(launches),
        activity=list(activity),
        last_version=last_version,
        last_pass=last_pass,
        profiles=profiles or {},
    )


def far_state(n):
    """A state that differs from ``far_state(0)`` by exactly ``n`` flags keys."""
    return {f"flags.k{i:02d}": ("x" if i < n else "o") for i in range(20)}


class TestVersionLaunch:
    def test_a_session_started_50_seconds_later_names_the_version(self):
        launch = SessionStart("cli", T + timedelta(seconds=50), V2)
        got = res(launches=[launch], last_version=V, last_pass=T - HOUR)
        assert got == (V2, "launch")

    @pytest.mark.parametrize(
        ("offset", "counts"),
        [
            (timedelta(0), False),  # the window is open at T
            (timedelta(seconds=-1), False),
            (timedelta(microseconds=1), True),
            (timedelta(minutes=5), True),  # and closed at T + 5 min
            (timedelta(minutes=5, seconds=1), False),
        ],
    )
    def test_window_edges(self, offset, counts):
        launch = SessionStart("cli", T + offset, V2)
        got = res(launches=[launch], last_version=V, last_pass=T - HOUR)
        assert got == ((V2, "launch") if counts else (V, "only"))

    def test_another_kind_launching_is_ignored(self):
        launch = SessionStart("desktop", T + 10 * timedelta(seconds=1), V2)
        assert res(launches=[launch], last_version=V, last_pass=T - HOUR) == (V, "only")

    def test_several_launches_with_one_version_still_launch(self):
        launches = [SessionStart("cli", T + i * MIN, V2) for i in (1, 2, 3)]
        assert res(launches=launches, last_version=V, last_pass=T - HOUR) == (V2, "launch")

    def test_launches_that_disagree_fall_through_to_the_next_rule(self):
        launches = [SessionStart("cli", T + MIN, V2), SessionStart("cli", T + 2 * MIN, V)]
        assert res(launches=launches, last_version=V, last_pass=T - HOUR) == (V, "only")

    def test_launch_wins_over_running(self):
        launch = SessionStart("desktop", T + MIN, V2)
        got = res("desktop", clients=(Client("desktop", V),), launches=[launch])
        assert got == (V2, "launch")


class TestVersionRunning:
    def test_one_known_version_of_the_kind(self):
        clients = (Client("cli", None), Client("desktop", V))
        assert res("desktop", clients=clients) == (V, "running")

    def test_beats_candidates(self):
        got = res(
            "desktop",
            clients=(Client("desktop", V),),
            last_version="2.1.335",
            last_pass=T - HOUR,
            activity=[Activity("desktop", T - MIN, "2.1.335")],
        )
        assert got == (V, "running")

    def test_the_cli_with_unknown_version_is_not_running_evidence(self):
        clients = (Client("cli", None), Client("desktop", V))
        got = res("cli", clients=clients, last_version=V2, last_pass=T - HOUR)
        assert got == (V2, "only")

    def test_an_unknown_version_beside_a_known_one_is_not_one_answer(self):
        # the `?` process could be the writer, so `running` must not name the known one
        clients = (Client("cli", None), Client("cli", V))
        got = res("cli", clients=clients, last_version=V2, last_pass=T - HOUR)
        assert got == (V2, "only")

    def test_two_versions_of_the_kind_are_not_one_answer(self):
        clients = (Client("desktop", V), Client("desktop", "2.1.335"))
        assert res("desktop", clients=clients) == (None, "ambiguous")

    def test_the_same_version_twice_is_still_one_answer(self):
        clients = (Client("cli", V), Client("cli", V))
        assert res("cli", clients=clients) == (V, "running")

    def test_unknown_clients_fall_through(self):
        got = res("cli", clients=None, last_version=V, last_pass=T - HOUR)
        assert got == (V, "only")


class TestVersionCandidates:
    def test_the_last_resolved_version_alone_is_only(self):
        assert res(last_version=V, last_pass=T - HOUR) == (V, "only")

    def test_requests_since_the_last_pass_add_candidates(self):
        act = [Activity("cli", T - 10 * MIN, V2)]
        got = res(
            post=far_state(0),
            activity=act,
            last_version=V,
            last_pass=T - HOUR,
            profiles={
                ("cli", V): (T - HOUR, far_state(0)),
                ("cli", V2): (T - 2 * HOUR, far_state(9)),
            },
        )
        # two candidates now, so the choice is by distance
        assert got == (V, "nearest")

    def test_requests_up_to_five_minutes_after_count_and_later_ones_do_not(self):
        at_edge = [Activity("cli", T + LAUNCH_WINDOW, V2)]
        past = [Activity("cli", T + LAUNCH_WINDOW + timedelta(seconds=1), V2)]
        base = {"last_version": V, "last_pass": T - HOUR, "post": far_state(1)}
        profiles = {("cli", V): (T - HOUR, far_state(0))}
        assert res(activity=at_edge, profiles=profiles, **base) == (None, "ambiguous")
        assert res(activity=past, profiles=profiles, **base) == (V, "only")

    def test_requests_before_the_last_pass_do_not_count(self):
        act = [Activity("cli", T - HOUR - timedelta(seconds=1), V2)]
        assert res(activity=act, last_version=V, last_pass=T - HOUR) == (V, "only")

    def test_requests_of_another_kind_do_not_count(self):
        act = [Activity("desktop", T - MIN, V2)]
        assert res(activity=act, last_version=V, last_pass=T - HOUR) == (V, "only")

    def test_a_profile_seen_within_24_hours_is_a_candidate(self):
        profiles = {
            ("cli", V): (T - HOUR, far_state(0)),
            ("cli", V2): (T - 23 * HOUR, far_state(9)),
        }
        got = res(post=far_state(0), last_version=V, last_pass=T - HOUR, profiles=profiles)
        assert got == (V, "nearest")

    def test_a_profile_older_than_24_hours_is_not(self):
        old = T - RECENT_PROFILE - timedelta(seconds=1)
        profiles = {("cli", V): (T - HOUR, far_state(0)), ("cli", V2): (old, far_state(9))}
        got = res(post=far_state(9), last_version=V, last_pass=T - HOUR, profiles=profiles)
        assert got == (V, "only")

    def test_a_profile_of_another_kind_is_not(self):
        profiles = {("cli", V): (T - HOUR, far_state(0)), ("desktop", V2): (T - HOUR, far_state(0))}
        got = res(post=far_state(0), last_version=V, last_pass=T - HOUR, profiles=profiles)
        assert got == (V, "only")

    def test_first_pass_of_a_kind_uses_its_latest_request_within_24_hours(self):
        act = [
            Activity("cli", T - 23 * HOUR, "2.1.300"),
            Activity("cli", T - HOUR, V2),
            Activity("cli", T - 2 * HOUR, V),
            Activity("desktop", T - MIN, "9.9.9"),  # another kind
        ]
        assert res(activity=act) == (V2, "only")

    def test_first_pass_ignores_requests_older_than_24_hours_and_later_ones(self):
        act = [
            Activity("cli", T - RECENT_PROFILE - timedelta(seconds=1), V),
            Activity("cli", T + timedelta(seconds=1), V2),
        ]
        assert res(activity=act) == (None, "ambiguous")

    def test_first_pass_with_nothing_to_go_on_is_ambiguous(self):
        assert res() == (None, "ambiguous")


class TestVersionNearest:
    def pick(self, near, far, *, post=None, profiles=None):
        profiles = profiles or {
            ("cli", V): (T - HOUR, far_state(near)),
            ("cli", V2): (T - 2 * HOUR, far_state(far)),
        }
        # post is far_state(0); a profile far_state(n) is n keys away
        return res(
            post=post or far_state(0),
            last_version=V2,
            last_pass=T - 2 * HOUR,
            profiles=profiles,
        )

    def test_one_against_thirteen(self):
        assert self.pick(1, 13) == (V, "nearest")

    def test_five_against_thirteen(self):
        assert self.pick(5, 13) == (V, "nearest")

    def test_five_against_eight_is_ambiguous(self):
        assert self.pick(5, 8) == (None, "ambiguous")

    def test_exactly_half_is_not_under_half(self):
        assert self.pick(4, 8) == (None, "ambiguous")
        assert self.pick(3, 8) == (V, "nearest")

    def test_a_tie_is_ambiguous(self):
        assert self.pick(5, 5) == (None, "ambiguous")

    def test_the_closer_one_wins_whichever_way_round(self):
        assert self.pick(13, 1) == (V2, "nearest")

    def test_distance_counts_tracked_keys_only(self):
        post = {**far_state(0), "unpin.x": True, "meta.m": True}
        near = {**far_state(1), "unpin.x": False}
        profiles = {("cli", V): (T - HOUR, near), ("cli", V2): (T - HOUR, far_state(4))}
        # 1 against 4 is under half; 3 against 6 (unpin and meta counted) would not be
        assert self.pick(0, 0, post=post, profiles=profiles) == (V, "nearest")

    def test_distance_is_type_strict(self):
        post = {"flags.a": 0, "flags.b": 0, "flags.c": 0, "flags.d": 0}
        close = dict(post)
        far = {k: False for k in post}  # 0 vs false: four differences
        profiles = {("cli", V): (T - HOUR, close), ("cli", V2): (T - HOUR, far)}
        assert self.pick(0, 0, post=post, profiles=profiles) == (V, "nearest")

    def test_distance_zero_against_anything(self):
        assert self.pick(0, 1) == (V, "nearest")

    def test_a_stateless_candidate_allows_nearest_only_at_distance_zero(self):
        profiles = {("cli", V): (T - HOUR, far_state(0))}
        kw = {"last_version": V2, "last_pass": T - HOUR}
        # V2 has no state: cannot be measured, so V wins only on an exact match
        assert res(post=far_state(0), profiles=profiles, **kw) == (V, "nearest")
        assert res(post=far_state(1), profiles=profiles, **kw) == (None, "ambiguous")


# --- assign_writers ------------------------------------------------------------------------------


def at(minutes):
    return T0 + timedelta(minutes=minutes)


class TestNotAFetch:
    def test_an_unpin_only_pass_has_no_writer(self):
        out = run([(at(0), cset()), (at(30), cset(**{"unpin.x": True}))])
        w = out[1]
        assert w.status == "not_a_fetch"
        assert (w.kind, w.version, w.how, w.prev_ts, w.state_ts, w.changes) == (None,) * 6
        assert w.watermark == 1

    def test_meta_only_is_not_a_fetch_either(self):
        out = run([(at(0), cset()), (at(30), cset(**{"meta.mirror_diverged": True}))])
        assert out[1].status == "not_a_fetch"

    def test_it_does_not_disturb_the_next_pass_of_the_profile(self):
        out = run(
            [
                (at(0), cset(**{"flags.shared": 0})),
                (at(30), cset(**{"flags.shared": 0, "unpin.x": True})),
                (at(60), cset(**{"flags.shared": 1, "unpin.x": True})),
            ]
        )
        assert out[2].status == "assigned"
        assert out[2].prev_ts == out[0].ts
        assert out[2].changes == (server("flags.shared", 0, 1),)

    def test_a_pass_that_also_changes_flags_is_a_fetch_and_hides_unpin_changes(self):
        out = run(
            [
                (at(0), cset(**{"flags.shared": 0})),
                (at(60), cset(**{"flags.shared": 1, "unpin.x": True})),
            ]
        )
        assert out[1].status == "assigned"
        assert out[1].changes == (server("flags.shared", 0, 1),)


class TestBaselineAndSingleProfile:
    def test_baseline_is_classified_like_a_pass(self):
        out = run([(at(0), cset())])
        w = out[0]
        assert (w.status, w.kind, w.version, w.how) == ("assigned", "cli", V, "only")
        assert w.watermark == 0
        assert w.votes == "cli=12 desktop=0"

    def test_profile_start_has_no_changes_and_names_itself_as_state(self):
        w = run([(at(0), cset())])[0]
        assert w.prev_ts is None
        assert w.changes is None
        assert w.state_ts == w.ts

    def test_baseline_version_is_the_latest_request_within_24_hours(self):
        activity = [
            Activity("cli", T0 - 30 * HOUR, "2.1.100"),
            Activity("cli", T0 - 5 * HOUR, V),
            Activity("cli", T0 - 2 * HOUR, V2),
        ]
        assert run([(at(0), cset())], activity=activity)[0].version == V2

    def test_only_one_client_running_every_pass_is_cli_and_nothing_is_ambiguous(self):
        clients = (Client("cli", None),)
        entries = [(at(0), cset(**{"flags.shared": 0}))]
        entries += [(at(60 * i), cset(**{"flags.shared": i}), clients) for i in range(1, 6)]
        out = run(entries)
        assert [w.status for w in out] == ["assigned"] * 6
        assert {w.kind for w in out} == {"cli"}
        assert {w.version for w in out} == {V}
        for prev, w in zip(out, out[1:], strict=False):
            assert w.prev_ts == prev.ts
        assert [w.changes for w in out[1:]] == [
            (server("flags.shared", i - 1, i),) for i in range(1, 6)
        ]

    def test_watermark_is_the_passes(self):
        out = run([(at(0), cset()), (at(60), cset(**{"flags.a": 1, "flags.b": 2}))])
        assert [w.watermark for w in out] == [0, 2]


class TestAmbiguousKind:
    def mixed(self):
        return {**sig_state(5, 4), "flags.shared": 1}

    def test_a_mixed_post_state_is_ambiguous_kind_with_its_votes(self):
        out = run([(at(0), cset(**{"flags.shared": 0})), (at(30), self.mixed())])
        w = out[1]
        assert w.status == "ambiguous_kind"
        assert w.votes == "cli=5 desktop=4"
        assert (w.kind, w.version, w.how, w.prev_ts, w.state_ts, w.changes) == (None,) * 6

    def test_it_leaves_every_profile_alone(self):
        out = run(
            [
                (at(0), cset(**{"flags.shared": 0})),
                (at(30), self.mixed()),
                (at(60), cset(**{"flags.shared": 1})),
            ]
        )
        assert out[2].status == "assigned"
        assert out[2].prev_ts == out[0].ts
        assert out[2].changes == (server("flags.shared", 0, 1),)


class TestInterleavedClients:
    """Issue #19: Desktop and the CLI write the cache in turn, each with its own full set."""

    def entries(self):
        return [
            (at(0), dset(**{"flags.shared": 0})),  # baseline, Desktop
            (at(30), cset(**{"flags.shared": 0})),  # C, profile_start
            (at(60), dset(**{"flags.shared": 0})),  # D
            (at(90), cset(**{"flags.shared": 1})),  # C gets the server change first
            (at(120), dset(**{"flags.shared": 1})),  # D one pass later
            (at(150), cset(**{"flags.shared": 1})),  # C
        ]

    def test_each_pass_is_named_for_its_own_client(self):
        out = run(self.entries())
        assert [w.kind for w in out] == ["desktop", "cli", "desktop", "cli", "desktop", "cli"]
        assert {w.status for w in out} == {"assigned"}
        assert {w.version for w in out} == {V}

    def test_exactly_one_server_change_per_profile_and_none_from_the_alternation(self):
        out = run(self.entries())
        found = [(w.ts, w.kind, c) for w in out for c in (w.changes or ())]
        assert [(ts, kind, c.key, c.old, c.new, c.status) for ts, kind, c in found] == [
            (out[3].ts, "cli", "flags.shared", 0, 1, "server"),
            (out[4].ts, "desktop", "flags.shared", 0, 1, "server"),
        ]
        # whatever the cache diff of a pass says, per-profile changes never name a signature key
        assert not any(c.key.startswith("flags.sig_") for _, _, c in found)
        assert not any(c.key.startswith("flags.only_") for _, _, c in found)

    def test_every_cli_pass_has_the_previous_cli_pass_as_prev_ts(self):
        out = run(self.entries())
        cli = [w for w in out if w.kind == "cli"]
        assert [w.prev_ts for w in cli] == [None, cli[0].ts, cli[1].ts]
        desktop = [w for w in out if w.kind == "desktop"]
        assert [w.prev_ts for w in desktop] == [None, desktop[0].ts, desktop[1].ts]

    def test_changes_are_none_at_profile_start_and_a_tuple_otherwise(self):
        out = run(self.entries())
        assert [w.changes for w in out[:2]] == [None, None]
        assert out[2].changes == ()  # Desktop between baseline and now: nothing moved for it
        assert out[5].changes == ()  # CLI repeating itself

    def test_state_ts_is_the_pass_that_introduced_the_state(self):
        out = run(self.entries())
        assert out[1].state_ts == out[1].ts  # profile_start
        assert out[3].state_ts == out[3].ts  # changed
        assert out[5].state_ts == out[3].ts  # nothing new since
        assert out[4].state_ts == out[4].ts
        assert out[2].state_ts == out[0].ts

    def test_a_profile_diff_is_not_the_cache_diff(self):
        out = run(self.entries())
        baseline_to_c = diff_states(dset(**{"flags.shared": 0}), cset(**{"flags.shared": 0}))
        assert len(baseline_to_c) > 1  # the cache really moved by many keys at t=30
        assert out[1].changes is None
        assert out[3].changes == (server("flags.shared", 0, 1),)


class TestCloseFetches:
    def test_two_fetches_two_seconds_apart(self):
        t = at(60)
        out = run(
            [
                (at(0), cset(**{"flags.shared": 0})),
                (t, dset(**{"flags.shared": 0})),
                (t + timedelta(seconds=2), cset(**{"flags.shared": 0, "flags.extra": 1})),
            ]
        )
        assert [w.kind for w in out] == ["cli", "desktop", "cli"]
        assert out[2].prev_ts == out[0].ts
        assert out[2].changes == (server("flags.extra", MISSING, 1),)

    def test_a_merged_burst_from_d_straight_to_c_is_c_and_d_is_untouched(self):
        out = run(
            [
                (at(0), dset(**{"flags.shared": 0})),
                (at(30), cset(**{"flags.shared": 0})),
                (at(60), dset(**{"flags.shared": 0})),
                # one burst: C's write and a server change, diffed straight against D's set
                (at(90), cset(**{"flags.shared": 1})),
                (at(120), dset(**{"flags.shared": 1})),
            ]
        )
        assert out[3].kind == "cli"
        assert out[3].prev_ts == out[1].ts
        assert out[3].changes == (server("flags.shared", 0, 1),)
        # Desktop's next pass is judged against Desktop's own previous pass, not the burst
        assert out[4].kind == "desktop"
        assert out[4].prev_ts == out[2].ts
        assert out[4].changes == (server("flags.shared", 0, 1),)


def old_set():
    return cset(**{f"flags.k{i}": "o" for i in range(8)})


def new_set():
    return cset(**{f"flags.k{i}": "n" for i in range(8)})


class TestVersionInAssign:
    def test_a_launch_makes_a_new_profile_even_when_the_kind_ran_another_version(self):
        launch = SessionStart("cli", at(60) + timedelta(seconds=50), V2)
        out = run([(at(0), old_set()), (at(60), new_set())], sessions=[launch])
        assert (out[1].status, out[1].version, out[1].how) == ("assigned", V2, "launch")
        assert out[1].prev_ts is None  # profile_start for 2.1.345
        assert out[1].changes is None

    def test_a_refetch_of_the_older_version_is_nearest_not_a_server_change(self):
        base, new = old_set(), new_set()
        post = {**base, "flags.z": 1}  # 1 key from the old set, 9 from the new
        launch = SessionStart("cli", at(60) + timedelta(seconds=50), V2)
        out = run([(at(0), base), (at(60), new), (at(120), post)], sessions=[launch])
        w = out[2]
        assert (w.status, w.version, w.how) == ("assigned", V, "nearest")
        assert w.prev_ts == out[0].ts
        assert w.changes == (server("flags.z", MISSING, 1),)

    def test_close_distances_are_ambiguous_version(self):
        base, new = old_set(), new_set()
        # 5 keys moved off the old set (5 away), and 5 + 3 = 8 away from the new one
        post = cset(**{f"flags.k{i}": ("p" if i < 5 else "o") for i in range(8)})
        launch = SessionStart("cli", at(60) + timedelta(seconds=50), V2)
        out = run([(at(0), base), (at(60), new), (at(120), post)], sessions=[launch])
        w = out[2]
        assert w.status == "ambiguous_version"
        assert w.kind == "cli"
        assert (w.version, w.how, w.prev_ts, w.state_ts, w.changes) == (None,) * 5
        assert w.votes == "cli=12 desktop=0"

    def test_an_unresolved_version_does_not_become_a_profile(self):
        base, new = old_set(), new_set()
        amb = cset(**{f"flags.k{i}": ("p" if i < 5 else "o") for i in range(8)})
        launch = SessionStart("cli", at(60) + timedelta(seconds=50), V2)
        after = {**new, "flags.z": 1}
        out = run(
            [(at(0), base), (at(60), new), (at(120), amb), (at(180), after)], sessions=[launch]
        )
        assert out[2].status == "ambiguous_version"
        assert out[3].version == V2  # one key from the new set: nearest
        assert out[3].prev_ts == out[1].ts
        assert out[3].changes == (server("flags.z", MISSING, 1),)

    def test_desktop_running_names_its_version(self):
        clients = (Client("cli", None), Client("desktop", V2))
        out = run(
            [
                (at(0), dset(**{"flags.shared": 0})),
                (at(60), dset(**{"flags.shared": 1}), clients),
            ],
            activity=[Activity("cli", T0 - HOUR, V), Activity("desktop", T0 - HOUR, V)],
        )
        assert (out[1].version, out[1].how) == (V2, "running")
        # a new version is a new profile: no change is reported against 2.1.341
        assert out[1].changes is None
        assert out[1].prev_ts is None


class TestChangeValues:
    def chain(self, values, gap=timedelta(hours=2)):
        """A CLI-only log where flags.t takes each of ``values`` in turn (MISSING = removed)."""
        entries, t = [], T0
        for v in values:
            state = cset()
            if v is not MISSING:
                state["flags.t"] = v
            entries.append((t, state))
            t += gap
        return run(entries)

    def test_absent_to_null_is_a_change_and_null_to_absent_too(self):
        out = self.chain([MISSING, None, MISSING])
        assert out[1].changes == (server("flags.t", MISSING, None),)
        assert out[2].changes == (server("flags.t", None, MISSING),)
        assert out[1].changes[0].old is MISSING
        assert out[1].changes[0].new is None

    def test_zero_to_false_is_a_change(self):
        out = self.chain([0, False])
        (change,) = out[1].changes
        assert change.key == "flags.t"
        assert type(change.old) is int
        assert change.new is False
        assert change.status == "server"

    def test_only_tracked_keys_appear(self):
        out = run(
            [
                (at(0), cset(**{"flags.shared": 0})),
                (at(60), cset(**{"flags.shared": 1, "unpin.q": 5, "meta.mirror_diverged": True})),
            ]
        )
        assert [c.key for c in out[1].changes] == ["flags.shared"]

    def test_experiment_keys_are_tracked(self):
        key = "experiment.e.experimentId"
        out = run([(at(0), cset()), (at(60), cset(**{key: "x"}))])
        assert out[1].changes == (server(key, MISSING, "x"),)

    def test_changes_are_ordered_by_key(self):
        out = run([(at(0), cset()), (at(60), cset(**{"flags.zz": 1, "flags.aa": 1}))])
        assert [c.key for c in out[1].changes] == ["flags.aa", "flags.zz"]


class TestFlaps:
    def two_passes(self, gap):
        return run(
            [
                (at(0), cset(**{"flags.shared": 0})),
                (at(60), cset(**{"flags.shared": 1})),
                (at(60) + gap, cset(**{"flags.shared": 0})),
            ]
        )

    @pytest.mark.parametrize(
        "gap", [timedelta(seconds=5), timedelta(minutes=9, seconds=59), timedelta(minutes=10)]
    )
    def test_an_undo_within_ten_minutes_marks_both_changes_flap(self, gap):
        out = self.two_passes(gap)
        assert out[1].changes == (ProfileChange("flags.shared", 0, 1, "flap"),)
        assert out[2].changes == (ProfileChange("flags.shared", 1, 0, "flap"),)

    @pytest.mark.parametrize(
        "gap", [timedelta(minutes=10, seconds=1), timedelta(hours=2), timedelta(hours=5)]
    )
    def test_an_undo_later_leaves_both_server(self, gap):
        out = self.two_passes(gap)
        assert out[1].changes == (server("flags.shared", 0, 1),)
        assert out[2].changes == (server("flags.shared", 1, 0),)

    def test_moving_to_a_third_value_is_not_an_undo(self):
        out = run(
            [
                (at(0), cset(**{"flags.shared": 0})),
                (at(60), cset(**{"flags.shared": 1})),
                (at(62), cset(**{"flags.shared": 2})),
            ]
        )
        assert out[1].changes == (server("flags.shared", 0, 1),)
        assert out[2].changes == (server("flags.shared", 1, 2),)

    def test_only_the_key_that_was_undone_is_flapped(self):
        out = run(
            [
                (at(0), cset(**{"flags.shared": 0, "flags.other": 0})),
                (at(60), cset(**{"flags.shared": 1, "flags.other": 1})),
                (at(61), cset(**{"flags.shared": 0, "flags.other": 1})),
            ]
        )
        assert out[1].changes == (
            server("flags.other", 0, 1),
            ProfileChange("flags.shared", 0, 1, "flap"),
        )
        assert out[2].changes == (ProfileChange("flags.shared", 1, 0, "flap"),)

    def test_pairs_are_disjoint_so_a_toggle_keeps_its_net_change(self):
        # 0 -> 1 -> 0 -> 1 within minutes: the first two pair up, the last is the net change
        out = run(
            [
                (at(0), cset(**{"flags.shared": 0})),
                (at(60), cset(**{"flags.shared": 1})),
                (at(61), cset(**{"flags.shared": 0})),
                (at(62), cset(**{"flags.shared": 1})),
            ]
        )
        assert out[1].changes == (ProfileChange("flags.shared", 0, 1, "flap"),)
        assert out[2].changes == (ProfileChange("flags.shared", 1, 0, "flap"),)
        assert out[3].changes == (server("flags.shared", 0, 1),)

    def test_another_kind_undoing_a_change_is_not_a_flap(self):
        out = run(
            [
                (at(0), cset(**{"flags.shared": 0})),
                (at(10), dset(**{"flags.shared": 1})),  # Desktop's profile starts at 1
                (at(60), cset(**{"flags.shared": 1})),  # CLI 0 -> 1
                (at(61), dset(**{"flags.shared": 0})),  # Desktop 1 -> 0, a minute later
            ]
        )
        assert (out[2].kind, out[3].kind) == ("cli", "desktop")
        assert out[2].changes == (server("flags.shared", 0, 1),)
        assert out[3].changes == (server("flags.shared", 1, 0),)

    def test_another_version_undoing_a_change_is_not_a_flap(self):
        w_only = {f"flags.w{i}": 1 for i in range(3)}
        out = run(
            [
                (at(0), cset(**{"flags.shared": 0, "flags.vx": 1})),  # V's profile
                (at(30), cset(**{"flags.shared": 1}, **w_only)),  # V2 launches
                (at(60), cset(**{"flags.shared": 1, "flags.vx": 1})),  # V: 0 -> 1
                (at(61), cset(**{"flags.shared": 0}, **w_only)),  # V2: 1 -> 0
            ],
            sessions=[SessionStart("cli", at(30) + timedelta(seconds=30), V2)],
        )
        assert [(w.version, w.how) for w in out[1:]] == [
            (V2, "launch"),
            (V, "nearest"),
            (V2, "nearest"),
        ]
        assert out[2].changes == (server("flags.shared", 0, 1),)
        assert out[3].changes == (server("flags.shared", 1, 0),)

    def test_the_window_is_per_profile_not_per_cache(self):
        # Desktop passes in between, and the cache diff of C's two passes is not adjacent
        out = run(
            [
                (at(0), cset(**{"flags.shared": 0})),
                (at(60), cset(**{"flags.shared": 1})),
                (at(61), dset(**{"flags.shared": 1})),
                (at(62), cset(**{"flags.shared": 0})),
            ]
        )
        assert out[1].kind == "cli"
        assert out[1].changes == (ProfileChange("flags.shared", 0, 1, "flap"),)
        assert out[3].changes == (ProfileChange("flags.shared", 1, 0, "flap"),)
