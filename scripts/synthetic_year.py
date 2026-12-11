#!/usr/bin/env python3
"""Build a synthetic cgw database of a given length, and time the readers on it.

    uv run python scripts/synthetic_year.py build DB [--days 365] [--seed 1]
    uv run python scripts/synthetic_year.py time DB [--since 30d]

The scale follows issue #31: one collector run, about 52 flag passes and 200 requests per day,
here as 26 passes per client (CLI and Desktop alternating), so by default a third of the CLI
passes change a few keys (`--change-rate`). Everything is invented: ids, keys and numbers.
Put DB under `~/.cache`, not `/tmp` (a year is about 250 MB). The timings back the performance
gate in ADR 0007 Decision 7.
"""

import argparse
import random
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from claude_growthbook_watcher.diff import diff_states
from claude_growthbook_watcher.impact_report import analyse, render
from claude_growthbook_watcher.records import Facts
from claude_growthbook_watcher.report import parse_since
from claude_growthbook_watcher.store import Store
from claude_growthbook_watcher.times import utc_iso
from claude_growthbook_watcher.writers import ABSENT, PRESENT, SIGNATURE

START = datetime(2026, 1, 1, tzinfo=UTC)
VERSION = "2.1.341"
KNOBS = [f"flags.synthetic_{i:02d}" for i in range(40)]
MODELS = ("model-a", "model-b")
EFFORTS = ("high", "medium")


def signature_state(kind: str, knobs: dict) -> dict:
    """A cache state that the writer classifier reads as `kind`, plus the changing knobs."""
    state: dict = {"flags.stable": 1}
    for entry in SIGNATURE:
        want = getattr(entry, kind)
        if want is not ABSENT:
            state[entry.key] = True if want is PRESENT else want
    return state | knobs


def build(db: Path, days: int, seed: int, change_rate: float) -> None:
    rng = random.Random(seed)
    with Store(db) as store:
        for s in range(days * 4):
            store.write_facts(Facts(sessions=[{"session_id": f"s{s:05d}", "entrypoint": "cli"}]))
        knobs = {k: rng.randrange(2) for k in KNOBS}
        desktop = signature_state("desktop", {})
        store.commit("flags", signature_state("desktop", knobs), [], ts=utc_iso(START),
                     attribution="startup_gap")  # fmt: skip
        state = signature_state("desktop", knobs)
        for day in range(days):
            base = START + timedelta(days=day)
            for n in range(26):
                for kind in ("cli", "desktop"):
                    at = base + timedelta(minutes=n * 55 + (0 if kind == "cli" else 27))
                    if kind == "cli" and rng.random() < change_rate:
                        for k in rng.sample(KNOBS, rng.randint(1, 3)):
                            knobs[k] = 1 - knobs[k]
                    new = signature_state("cli", knobs) if kind == "cli" else desktop
                    store.commit("flags", new, diff_states(state, new), ts=utc_iso(at),
                                 attribution="server")  # fmt: skip
                    state = new
            requests, calls = [], []
            for r in range(200):
                at = base + timedelta(seconds=r * 400 + rng.randrange(300))
                session = f"s{day * 4 + r // 50:05d}"
                mid = f"d{day:03d}r{r:03d}"
                stop = "tool_use" if rng.random() < 0.9 else "end_turn"
                requests.append({
                    "message_id": mid, "session_id": session, "ts": utc_iso(at),
                    "agent_id": "a1" if rng.random() < 0.2 else None,
                    "model": rng.choice(MODELS), "effort": rng.choice(EFFORTS),
                    "cc_version": VERSION, "stop_reason": stop,
                    "input_tokens": rng.randrange(50, 500),
                    "cache_read_tokens": rng.randrange(1000, 20000),
                    "output_tokens": rng.randrange(20, 2000),
                    "thinking_tokens": rng.randrange(0, 500),
                })  # fmt: skip
                if stop == "tool_use":
                    calls.append(
                        {"tool_use_id": f"t{mid}", "message_id": mid, "session_id": session,
                         "ts": utc_iso(at), "name": "Read"}
                    )  # fmt: skip
            store.write_facts(Facts(requests=requests, tool_calls=calls))
        end = START + timedelta(days=days)
        store._conn.execute(
            "INSERT INTO collector_runs (started_at, alive_at, startup_flag_events, reconstructed)"
            " VALUES (?, ?, 0, 0)",
            (utc_iso(START - timedelta(hours=1)), utc_iso(end)),
        )
        store._conn.commit()
        t = time.time()
        store.rebuild_writers()
        print(f"rebuild_writers {time.time() - t:.1f}s", file=sys.stderr)


def timed(label: str, fn):
    t = time.time()
    out = fn()
    print(f"{label}: {time.time() - t:.2f}s")
    return out


def run_time(db: Path, since: str | None) -> None:
    with Store(db, read_only=True) as store:
        count = "SELECT COUNT(*) FROM requests_flagged"
        timed("requests_flagged (count)", lambda: store.rows(count))
        cutoff = parse_since(since, now=START + timedelta(days=_days(store))) if since else None
        label = f"cgw impact --since {since or 'all'}"
        results = timed(label, lambda: analyse(store, since=cutoff))
        counts: dict[str, int] = {}
        for r in results:
            counts[r.verdict] = counts.get(r.verdict, 0) + 1
        print(f"{len(results)} groups: {counts}")
        timed("render", lambda: render(results))


def _days(store: Store) -> int:
    latest = store.rows("SELECT MAX(ts) AS t FROM requests")[0]["t"]
    return (datetime.fromisoformat(latest) - START).days + 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("db", type=Path)
    b.add_argument("--days", type=int, default=365)
    b.add_argument("--seed", type=int, default=1)
    b.add_argument(
        "--change-rate", type=float, default=0.33,
        help="chance that a CLI pass changes keys; low values give long states, so the "
        "comparisons have enough sessions to run in full",
    )  # fmt: skip
    t = sub.add_parser("time")
    t.add_argument("db", type=Path)
    t.add_argument("--since", default=None)
    args = ap.parse_args(argv)
    if args.cmd == "build":
        if args.db.exists():
            sys.exit(f"{args.db} exists; remove it first")
        build(args.db, args.days, args.seed, args.change_rate)
    else:
        run_time(args.db, args.since)


if __name__ == "__main__":
    main()
