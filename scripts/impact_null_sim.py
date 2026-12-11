#!/usr/bin/env python3
"""How often does `cgw impact` call pure noise `shifted`? (ADR 0007, Decision 5)

Every request is drawn from one distribution, so a group judged `shifted` is a false positive.
With k exchangeable placebos the expected rate is about 1/(k+1): 10% for the 9 that `shifted`
needs. The ADR's claims about the false-positive rate come from this script.

    uv run python scripts/impact_null_sim.py                              # alike sizes
    uv run python scripts/impact_null_sim.py --real-sessions 3 --placebo-sessions 20
    uv run python scripts/impact_null_sim.py --duplicate-placebo         # 9 copies of one

The sample sizes are synthetic and small on purpose; it checks the rule, not live traffic.
"""

import argparse
import math
import random
import sys
import time
from datetime import UTC, datetime

from claude_growthbook_watcher.impact import MIN_PLACEBOS, Metric, Sample, assess, compare
from claude_growthbook_watcher.times import utc_iso

START = utc_iso(datetime(2026, 12, 10, tzinfo=UTC))


def draw(rng, tag, strata, metrics, sessions, per_session):
    """One side of one comparison: a session-level effect plus request noise, per metric."""
    out = []
    for st in range(strata):
        for s in range(sessions):
            level = {m.name: rng.gauss(0, 1) for m in metrics}
            for _ in range(per_session):
                values = {m.name: level[m.name] + rng.gauss(0, 1) for m in metrics}
                out.append(Sample(f"{tag}{st}-{s}", f"model{st}", "high", False, START, values))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--groups", type=int, default=100)
    ap.add_argument("--placebos", type=int, default=MIN_PLACEBOS)
    ap.add_argument("--strata", type=int, default=2)
    ap.add_argument("--metrics", type=int, default=3)
    ap.add_argument("--real-sessions", type=int, default=6)
    ap.add_argument("--placebo-sessions", type=int, default=None, help="default: as the real")
    ap.add_argument("--per-session", type=int, default=10)
    ap.add_argument("--resamples", type=int, default=200)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--duplicate-placebo", action="store_true", help="one placebo, repeated")
    args = ap.parse_args(argv)

    placebo_sessions = args.placebo_sessions or args.real_sessions
    metrics = [Metric(f"m{i}") for i in range(args.metrics)]
    rng = random.Random(args.seed)

    def side(tag, sessions):
        return draw(rng, tag, args.strata, metrics, sessions, args.per_session)

    def run(tag, sessions):
        return compare(
            side(tag + "b", sessions), side(tag + "a", sessions), metrics, resamples=args.resamples
        )

    shifted = 0
    started = time.time()
    for g in range(args.groups):
        real = run(f"r{g}", args.real_sessions)
        if args.duplicate_placebo:
            placebos = [run(f"p{g}", placebo_sessions)] * args.placebos
        else:
            placebos = [run(f"p{g}-{i}", placebo_sessions) for i in range(args.placebos)]
        shifted += assess(real, placebos).verdict == "shifted"
    rate = shifted / args.groups
    se = math.sqrt(max(rate * (1 - rate), 0.01) / args.groups)
    print(
        f"{shifted}/{args.groups} noise groups judged shifted = {rate:.1%} (+/- {se:.1%}); "
        f"nominal {1 / (args.placebos + 1):.1%}; {(time.time() - started) / args.groups:.2f}s/group"
    )


if __name__ == "__main__":
    sys.exit(main())
