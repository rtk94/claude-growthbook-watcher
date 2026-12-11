"""`cgw impact` stage 3, data layer: groups, request samples and placebo splits from the database.

ADR 0007 Decisions 3 to 5 and 7. The database is built the way the collector and `cgw ingest`
build it (a flag log, collector runs, ingested requests, `rebuild_writers`), then read back.
"""

import pytest
from test_writers_store import Log, iso, seed_session, sig_state

from claude_growthbook_watcher.diff import MISSING
from claude_growthbook_watcher.impact import Sample
from claude_growthbook_watcher.impact_data import (
    MAX_PLACEBOS,
    Placebo,
    decode,
    impact_metrics,
    load_groups,
    load_samples,
    load_zero_change_passes,
    nearest,
    split_placebos,
    state_of,
)
from claude_growthbook_watcher.records import Facts
from claude_growthbook_watcher.store import Store

V = "2.1.341"


def build(db, requests=(), tool_calls=(), big=0, tail=None):
    """A cli profile with two states: knob 0 from minute 30, knob 1 from minute 150.

    Passes (minute: writer): 0 desktop baseline, 30 cli, 60 desktop, 90 cli (no change), 120
    desktop, 150 cli (knob 0 -> 1: the one server change), 180 desktop, 210 cli and 270 cli
    (no change). The cli state periods are therefore [30, 150) and [150, ...). Four cli sessions
    (s1 to s4) exist; `big` extra keys change together with the knob at minute 150.

    `tail` adds later cli passes: "undo" sets the knob and the big keys back at minute 330 (a
    second change that reverses the first); "second" adds a key at 330 (a third state) and two
    no-change passes in it, at 390 and 450.
    """
    with Store(db) as store:
        for sid in ("s1", "s2", "s3", "s4"):
            seed_session(store, sid, "cli", [(f"seed-{sid}", -5, V)])
        for sid in ("n1", "n2", "n3", "n4", "m1", "m2", "m3", "m4"):  # sessions that start later
            seed_session(store, sid, "cli")
        log = Log(store)
        log.baseline(sig_state("desktop", knob=0), 0)
        passes = [
            (30, "cli", {"knob": 0}),
            (60, "desktop", {"knob": 0}),
            (90, "cli", {"knob": 0}),
            (120, "desktop", {"knob": 0}),
            (150, "cli", {"knob": 1}),
            (180, "desktop", {"knob": 0}),
            (210, "cli", {"knob": 1}),
            (240, "desktop", {"knob": 0}),
            (270, "cli", {"knob": 1}),
        ]
        if tail == "undo":
            passes += [(300, "desktop", {"knob": 0}), (330, "cli", {"knob": 0})]
        if tail == "second":
            passes += [
                (300, "desktop", {"knob": 0}),
                (330, "cli", {"knob": 1, "knob2": 1}),
                (360, "desktop", {"knob": 0}),
                (390, "cli", {"knob": 1, "knob2": 1}),
                (420, "desktop", {"knob": 0}),
                (450, "cli", {"knob": 1, "knob2": 1}),
            ]
        for minute, kind, knobs in passes:
            extras = {f"big{i:02d}": knobs["knob"] for i in range(big)}
            log.pass_(sig_state(kind, **knobs, **extras), minute)
        store.write_facts(Facts(requests=list(requests), tool_calls=list(tool_calls)))
        store._conn.execute(
            "INSERT INTO collector_runs (started_at, alive_at, startup_flag_events, reconstructed)"
            " VALUES (?, ?, 0, 0)",
            (iso(-60), iso(600)),
        )
        store._conn.commit()
        store.rebuild_writers()


def req(mid, minute, *, session="s1", agent=None, **kw):
    row = {
        "message_id": mid,
        "session_id": session,
        "agent_id": agent,
        "ts": iso(minute),
        "model": "model-x",
        "effort": "high",
        "cc_version": V,
        "stop_reason": "tool_use",
        "input_tokens": 100,
        "cache_read_tokens": 300,
        "output_tokens": 50,
        "thinking_tokens": 10,
    }
    return row | kw


def at_minutes(*minutes, **kw):
    return [req(f"m{m}", m, **kw) for m in minutes]


S0, S1 = iso(30), iso(150)  # state_ts of the two cli states


# --- decode ------------------------------------------------------------------------------------


def test_decode_tells_an_absent_key_from_a_null_value():
    assert decode(None) is MISSING
    assert decode("null") is None
    assert decode("false") is False
    assert decode("0") == 0
    assert decode('"off"') == "off"
    assert decode("[1, 2]") == [1, 2]


# --- groups ------------------------------------------------------------------------------------


def test_load_groups_reads_server_changes_only_with_decoded_values(tmp_path):
    db = tmp_path / "cgw.db"
    build(db)
    with Store(db, read_only=True) as store:
        (group,) = load_groups(store)
    assert (group.ts, group.kind, group.version) == (iso(150), "cli", V)
    assert group.prev_ts == iso(90)  # the profile's previous pass, which changed nothing
    ((change,),) = [group.changes]
    assert (change.key, change.old, change.new) == ("flags.knob", 0, 1)


def test_load_groups_skips_flaps_and_filters_by_kind(tmp_path):
    db = tmp_path / "cgw.db"
    build(db)
    with Store(db) as store:
        store._conn.execute(
            "INSERT INTO client_flag_changes (ts, kind, version, prev_ts, key, old_json,"
            " new_json, status) VALUES (?, 'cli', ?, ?, 'flags.f', '1', '2', 'flap')",
            (iso(200), V, iso(150)),
        )
        store._conn.execute(
            "INSERT INTO client_flag_changes (ts, kind, version, prev_ts, key, old_json,"
            " new_json, status) VALUES (?, 'desktop', ?, ?, 'flags.d', NULL, '\"x\"', 'server')",
            (iso(201), V, iso(180)),
        )
        store._conn.commit()
        assert [g.kind for g in load_groups(store)] == ["cli", "desktop"]
        assert [g.kind for g in load_groups(store, kind="cli")] == ["cli"]
        (desktop,) = load_groups(store, kind="desktop")
        assert desktop.changes[0].old is MISSING and desktop.changes[0].new == "x"


# --- state of a pass ---------------------------------------------------------------------------


def test_state_of_names_the_state_a_pass_belongs_to_even_when_it_changed_nothing(tmp_path):
    db = tmp_path / "cgw.db"
    build(db)
    with Store(db, read_only=True) as store:
        assert state_of(store, iso(30)) == S0
        assert state_of(store, iso(90)) == S0  # a pass with no change keeps the earlier state
        assert state_of(store, iso(150)) == S1
        assert state_of(store, iso(270)) == S1
        assert state_of(store, iso(31)) is None  # not a pass


# --- samples -----------------------------------------------------------------------------------


def test_samples_are_bucketed_by_version_and_state_with_their_values(tmp_path):
    db = tmp_path / "cgw.db"
    calls = [
        {"tool_use_id": "t1", "message_id": "m40", "session_id": "s1", "ts": iso(40), "name": "A"},
        {"tool_use_id": "t2", "message_id": "m40", "session_id": "s1", "ts": iso(40), "name": "B"},
    ]
    build(db, at_minutes(40, 50, 100) + at_minutes(160, 170, 220, 230, 280), calls)
    with Store(db, read_only=True) as store:
        loaded = load_samples(store, "cli")
    assert sorted((v, s) for v, s in loaded.by_state) == [(V, S0), (V, S1)]
    before = {x.ts: x for x in loaded.by_state[(V, S0)]}
    assert len(before) == 3 and len(loaded.by_state[(V, S1)]) == 5
    first = before[iso(40)]
    assert first.session_id == "s1" and first.model == "model-x" and first.effort == "high"
    assert first.subagent is False
    assert first.session_start == iso(-5)  # the session's earliest request
    assert first.values["output_tokens"] == 50
    assert first.values["thinking_tokens"] == 10
    assert first.values["tool_calls"] == 2
    assert first.values["cache_read_share"] == pytest.approx(300 / 400)
    assert before[iso(50)].values["tool_calls"] == 0


def test_stop_reasons_become_indicator_metrics(tmp_path):
    db = tmp_path / "cgw.db"
    rows = [
        req("a", 40, stop_reason="tool_use"),
        req("b", 50, stop_reason="end_turn"),
        req("c", 60, stop_reason=None),
    ]
    build(db, rows)
    with Store(db, read_only=True) as store:
        loaded = load_samples(store, "cli")
    by_ts = {x.ts: x for x in loaded.by_state[(V, S0)]}
    assert by_ts[iso(40)].values["stop:tool_use"] == 1.0
    assert by_ts[iso(40)].values["stop:end_turn"] == 0.0
    assert by_ts[iso(50)].values["stop:end_turn"] == 1.0
    assert by_ts[iso(60)].values["stop:tool_use"] is None  # no recorded stop reason
    assert loaded.stop_reasons == ("end_turn", "tool_use")


def test_the_metric_list_has_the_adr_metrics_and_one_share_per_stop_reason():
    metrics = impact_metrics(("end_turn", "tool_use"))
    assert [(m.name, m.share) for m in metrics] == [
        ("output_tokens", False),
        ("thinking_tokens", False),
        ("tool_calls", False),
        ("cache_read_share", False),
        ("stop:end_turn", True),
        ("stop:tool_use", True),
    ]


def test_subagent_requests_are_marked(tmp_path):
    db = tmp_path / "cgw.db"
    build(db, [req("main", 40), req("sub", 41, agent="agent-1")])
    with Store(db, read_only=True) as store:
        loaded = load_samples(store, "cli")
    flags = {x.ts: x.subagent for x in loaded.by_state[(V, S0)]}
    assert flags == {iso(40): False, iso(41): True}


def test_only_requests_with_a_known_client_state_are_samples(tmp_path):
    db = tmp_path / "cgw.db"
    rows = [
        req("ok", 40),
        req("before_log", -90),  # before the first collector run
        req("other_version", 41, cc_version="2.1.999"),
        req("no_version", 42, cc_version=None),
    ]
    build(db, rows)
    with Store(db, read_only=True) as store:
        loaded = load_samples(store, "cli")
    kept = {(v, x.ts) for (v, _), xs in loaded.by_state.items() for x in xs}
    assert (V, iso(40)) in kept
    assert all(ts != iso(-90) and ts != iso(42) for _, ts in kept)


def test_samples_of_other_clients_are_not_loaded(tmp_path):
    db = tmp_path / "cgw.db"
    build(db, at_minutes(40))
    with Store(db) as store:
        seed_session(store, "d1", "claude-desktop", [("dm", 70, V)])
        store.rebuild_writers()
    with Store(db, read_only=True) as store:
        loaded = load_samples(store, "cli")
        desktop = load_samples(store, "desktop")
    assert {x.session_id for xs in loaded.by_state.values() for x in xs} == {"s1"}
    assert {x.session_id for xs in desktop.by_state.values() for x in xs} == {"d1"}


# --- placebo splits ----------------------------------------------------------------------------


def test_zero_change_passes_are_listed_per_state(tmp_path):
    db = tmp_path / "cgw.db"
    build(db)
    with Store(db, read_only=True) as store:
        zero = load_zero_change_passes(store, "cli")
    assert zero == {(V, S0): [iso(90)], (V, S1): [iso(210), iso(270)]}


def sample(minute, session="s1"):
    return Sample(session, "m", "high", False, iso(0), {"x": 1.0}, ts=iso(minute))


def test_a_placebo_splits_a_state_at_the_zero_change_pass_that_balances_it():
    state = [sample(m) for m in (160, 170, 220, 230, 280)]
    found = split_placebos(
        {(V, S1): state}, {(V, S1): [iso(210), iso(270)]}, exclude_states=set(), version=V
    )
    (placebo,) = found
    assert placebo == Placebo(S1, iso(210), tuple(state[:2]), tuple(state[2:]))


def test_a_split_needs_requests_on_both_sides():
    state = [sample(m) for m in (160, 170)]
    found = split_placebos({(V, S1): state}, {(V, S1): [iso(210)]}, exclude_states=set(), version=V)
    assert found == []


def test_states_of_the_real_change_and_other_versions_are_never_placebos():
    both = [sample(m) for m in (40, 100)]
    other = [sample(m) for m in (40, 100)]
    found = split_placebos(
        {(V, S0): both, ("2.1.999", S0): other},
        {(V, S0): [iso(90)], ("2.1.999", S0): [iso(90)]},
        exclude_states={S0},
        version=V,
    )
    assert found == []
    found = split_placebos(
        {(V, S0): both, ("2.1.999", S0): other},
        {(V, S0): [iso(90)], ("2.1.999", S0): [iso(90)]},
        exclude_states=set(),
        version=V,
    )
    assert [p.state for p in found] == [S0]


def test_one_placebo_per_state_so_that_placebos_never_share_requests():
    first = [sample(m) for m in (160, 170, 220, 230, 280)]
    second = [sample(m) for m in (300, 310, 330, 340)]
    S2 = iso(290)
    found = split_placebos(
        {(V, S1): first, (V, S2): second},
        {(V, S1): [iso(210), iso(270)], (V, S2): [iso(320), iso(335)]},
        exclude_states=set(),
        version=V,
    )
    assert [p.state for p in found] == [S1, S2]  # two passes in each state, one placebo each
    used = [id(x) for p in found for x in p.before + p.after]
    assert len(used) == len(set(used)) == len(first) + len(second)


def test_a_session_starts_at_its_first_request_or_mark_whichever_is_earlier(tmp_path):
    db = tmp_path / "cgw.db"
    build(db, at_minutes(40, session="s2"))
    with Store(db) as store:
        seed_session(store, "s2", "cli", marks=[("mk", -30)])  # a prompt before the first request
    with Store(db, read_only=True) as store:
        loaded = load_samples(store, "cli")
    (only,) = [x for xs in loaded.by_state.values() for x in xs if x.session_id == "s2"]
    assert only.session_start == iso(-30)


def test_a_request_exactly_at_the_split_belongs_to_the_after_half():
    state = [sample(m) for m in (160, 210, 280)]
    (placebo,) = split_placebos(
        {(V, S1): state}, {(V, S1): [iso(210)]}, exclude_states=set(), version=V
    )
    assert [x.ts for x in placebo.before] == [iso(160)]
    assert [x.ts for x in placebo.after] == [iso(210), iso(280)]


def placebo_at(minute):
    return Placebo(iso(minute), iso(minute), (), ())


def test_the_nearest_placebos_are_kept_oldest_first():
    found = [placebo_at(m) for m in (10, 50, 90, 130, 170, 210)]
    kept = nearest(found, iso(100), limit=3)
    assert [p.split_ts for p in kept] == [iso(50), iso(90), iso(130)]


def test_nearest_keeps_everything_under_the_limit_and_the_default_is_thirty():
    found = [placebo_at(m) for m in (10, 50)]
    assert nearest(found, iso(100), limit=5) == found
    assert MAX_PLACEBOS == 30
    assert len(nearest([placebo_at(m) for m in range(40)], iso(0))) == 30


def test_equally_near_placebos_are_chosen_the_same_way_every_time():
    found = [placebo_at(m) for m in (80, 120)]  # both 20 minutes from 100
    assert [p.split_ts for p in nearest(found, iso(100), limit=1)] == [iso(80)]
    assert [p.split_ts for p in nearest(found[::-1], iso(100), limit=1)] == [iso(80)]
