"""`cgw` entry point."""

import argparse
import logging
import sys
from pathlib import Path

from .diff import MISSING
from .sources import resolve_sources
from .store import Event, Store, default_db_path
from .watch import DEFAULT_DEBOUNCE, Collector, watch_loop


def _add_common(parser: argparse.ArgumentParser, *, suppress: bool) -> None:
    """Common options, accepted before *or* after the subcommand.

    The subcommand's copies default to SUPPRESS: with an ordinary default, argparse applies it
    after parsing the top level and silently overwrites `cgw --db X watch` with None.
    """
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        default=argparse.SUPPRESS if suppress else False,
        help="log every pass",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=argparse.SUPPRESS if suppress else None,
        help="database path (default $CGW_DB)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cgw",
        description="Watch Claude Code's feature flags and model/effort settings.",
    )
    _add_common(parser, suppress=False)
    subcommands = parser.add_subparsers(dest="command", required=True)
    watch = subcommands.add_parser("watch", help="collect changes as they happen")
    _add_common(watch, suppress=True)
    watch.add_argument("--once", action="store_true", help="one pass, then exit")
    watch.add_argument(
        "--debounce",
        type=float,
        default=DEFAULT_DEBOUNCE,
        metavar="SECONDS",
        help=f"quiet period before a pass (default {DEFAULT_DEBOUNCE})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    db_path = args.db or default_db_path()
    with Store(db_path) as store:
        collector = Collector(store=store, sources=resolve_sources())
        if args.once:
            _collect_once(collector, store)
            return 0
        print(f"watching for changes; recording to {db_path}", flush=True)
        watch_loop(collector, debounce=args.debounce)
    return 0


def _collect_once(collector: Collector, store: Store) -> None:
    fresh = [
        source.name
        for source in collector.sources
        if store.get_marker(f"seen.{source.name}") is None
    ]
    last_id = store.latest_event_id()
    collector.collect_all(startup=True)
    # Only sources that really got recorded: an unreadable one is skipped, and claiming a
    # "baseline of 0 keys" for it would be a lie.
    recorded = [name for name in fresh if store.get_marker(f"seen.{name}") is not None]
    for name in sorted(recorded):
        print(f"baseline recorded for {name}: {len(store.load_state(name))} keys")
    # By id, not "the N newest": the installed service may be writing to the same database.
    written = store.query_events(after_id=last_id)
    if not written:
        if not recorded:
            print("no changes")
        return
    for event in reversed(written):
        print(f"{event.ts}  {event.source}  {event.key}: {_show(event.old)} -> {_show(event.new)}")
        print(f"    {_attribution(event)}")


def _attribution(event: Event) -> str:
    line = f"attribution: {event.attribution}"
    if event.detail:
        line += f" ({event.detail})"
    if event.cc_version:
        line += f" [claude {event.cc_version}]"
    return line


def _show(value: object) -> str:
    return "absent" if value is MISSING else repr(value)
