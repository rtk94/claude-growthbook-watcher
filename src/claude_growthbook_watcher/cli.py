"""`cgw` entry point."""

import argparse
import logging
import os
import shutil
import sqlite3
import sys
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path

from .backup import DEFAULT_KEEP, BackupError, backup_sqlite, scrub_identifying_text
from .diff import MISSING
from .impact import MIN_N
from .impact_report import analyse as analyse_impact
from .impact_report import render as render_impact
from .ingest import IngestAlreadyRunning, ProjectsDirNotFound, run_ingest
from .report import parse_since, query_writers, render
from .sessions_report import query_sessions
from .sessions_report import render as render_sessions
from .sources import resolve_sources
from .status import Unavailable, fail_line, is_active, read_status, render_line
from .status import render as render_status
from .store import SCHEMA_VERSION, Event, Store, default_db_path
from .unit import UnitExists, install_unit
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


def _counting_number(text: str) -> int:
    """A non-negative int. SQLite reads a negative LIMIT as "unlimited", the opposite of intent."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if value < 0:
        raise argparse.ArgumentTypeError(f"must not be negative, got {value}")
    return value


def _keep_count(text: str) -> int:
    """At least 1: ``--keep 0`` would delete the backup just written."""
    value = _counting_number(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cgw",
        description="Watch Claude Code's feature flags and model/effort settings.",
    )
    # Long form only: -v is --verbose.
    parser.add_argument(
        "--version", action="version", version=f"cgw {version('claude-growthbook-watcher')}"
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

    report = subcommands.add_parser("report", help="show the change timeline")
    _add_common(report, suppress=True)
    report.add_argument("--key", metavar="GLOB", help="only keys matching this glob")
    report.add_argument(
        "--source", choices=("flags", "settings", "prompts"), help="only this source"
    )
    report.add_argument(
        "--since", metavar="WHEN", help="only changes since 30m, 24h, 7d, 2026-12-09, ..."
    )
    report.add_argument(
        "--limit", type=_counting_number, metavar="N", help="at most N changes, the newest"
    )

    unit = subcommands.add_parser("install-unit", help="write the systemd user unit")
    _add_common(unit, suppress=True)
    unit.add_argument("--force", action="store_true", help="replace an edited unit file")

    ingest = subcommands.add_parser("ingest", help="read session transcripts into the database")
    _add_common(ingest, suppress=True)
    ingest.add_argument("--full", action="store_true", help="re-read every transcript from byte 0")

    sessions = subcommands.add_parser("sessions", help="show per-session metrics and flag state")
    _add_common(sessions, suppress=True)
    sessions.add_argument(
        "--since", metavar="WHEN", help="only sessions started since 30m, 24h, 7d, 2026-12-09, ..."
    )
    sessions.add_argument("--project", metavar="GLOB", help="project directory name")
    sessions.add_argument("--model", metavar="GLOB", help="any model the session used")
    sessions.add_argument(
        "--limit", type=_counting_number, metavar="N", help="at most N sessions, the newest"
    )

    impact = subcommands.add_parser(
        "impact", help="compare requests before and after each server flag change"
    )
    _add_common(impact, suppress=True)
    impact.add_argument("--key", metavar="GLOB", help="only changes that touched a matching key")
    impact.add_argument(
        "--since", metavar="WHEN", help="only changes since 30m, 24h, 7d, 2026-12-09, ..."
    )
    impact.add_argument("--kind", choices=("cli", "desktop"), default="cli", help="client kind")
    impact.add_argument(
        "--min-n",
        type=_keep_count,
        default=MIN_N,
        metavar="N",
        help=f"requests needed per side of a stratum (default {MIN_N})",
    )
    impact.add_argument(
        "--include-suspect",
        action="store_true",
        help="also compare groups that look like account switches",
    )
    impact.add_argument(
        "--new-sessions-only",
        action="store_true",
        help="after the change, count only sessions that started after it",
    )

    status = subcommands.add_parser(
        "status", help="is the collector running, and what has it caught lately"
    )
    _add_common(status, suppress=True)
    status.add_argument(
        "--line",
        action="store_true",
        help="one coloured line for a status bar (NO_COLOR turns colour off)",
    )

    backup = subcommands.add_parser(
        "backup", help="write a consistent, gzipped copy of the database and prune old copies"
    )
    _add_common(backup, suppress=True)
    backup.add_argument("directory", type=Path, help="where to write cgw-<UTC stamp>.db.gz")
    backup.add_argument(
        "--keep",
        type=_keep_count,
        default=None,
        metavar="N",
        help=f"keep the newest N backups (default {DEFAULT_KEEP}); with --scrub, N scrubbed copies",
    )
    backup.add_argument(
        "--scrub",
        action="store_true",
        help="replace project names, transcript paths and event details, for sharing",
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
    if args.command == "install-unit":
        # The effective path, not args.db: with $CGW_DB set, a unit without --db would make the
        # service write one database while `cgw report` read another, forever showing nothing.
        return _install_unit(db_path=db_path, force=args.force)
    if args.command == "ingest":
        return _ingest(db_path, full=args.full)
    if args.command == "backup":
        return _backup(db_path, args)
    if args.command == "report":
        return _report(db_path, args)
    if args.command == "sessions":
        return _sessions(db_path, args)
    if args.command == "impact":
        return _impact(db_path, args)
    if args.command == "status":
        return _status(db_path, line=args.line)
    with Store(db_path) as store:
        collector = Collector(store=store, sources=resolve_sources())
        if args.once:
            _collect_once(collector, store)
            return 0
        print(f"watching for changes; recording to {db_path}", flush=True)
        watch_loop(collector, debounce=args.debounce)
    return 0


def _report(db_path: Path, args: argparse.Namespace) -> int:
    try:
        since = parse_since(args.since) if args.since else None
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    if not db_path.exists():
        print(
            f"no database at {db_path}; run `cgw watch --once` first to record a baseline",
            file=sys.stderr,
        )
        return 1
    try:
        # Read-only, so a report can never block or be blocked by the running service, and
        # never brings a database into being just by looking for one.
        store = Store(db_path, read_only=True)
    except (sqlite3.DatabaseError, RuntimeError, OSError) as exc:
        # Not just OperationalError: a file that is not a database raises DatabaseError, and a
        # newer schema raises RuntimeError. Either way the reader wants a sentence, not a stack.
        print(f"cannot read {db_path}: {exc}", file=sys.stderr)
        return 1
    with store:
        try:
            events = store.query_events(
                source=args.source, key_glob=args.key, since=since, limit=args.limit
            )
        except sqlite3.DatabaseError as exc:
            print(f"cannot read the event log in {db_path}: {exc}", file=sys.stderr)
            return 1
        writers = query_writers(store) if args.verbose else None
    for line in render(events, verbose=args.verbose, writers=writers):
        print(line)
    return 0


def _sessions(db_path: Path, args: argparse.Namespace) -> int:
    try:
        since = parse_since(args.since) if args.since else None
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    if not db_path.exists():
        print(f"no database at {db_path}; run `cgw ingest` first", file=sys.stderr)
        return 1
    try:
        store = Store(db_path, read_only=True)
    except (sqlite3.DatabaseError, RuntimeError, OSError) as exc:
        print(f"cannot read {db_path}: {exc}", file=sys.stderr)
        return 1
    with store:
        try:
            version = store.schema_version()
            if version < 3:
                print(
                    f"{db_path} predates session metrics (schema version "
                    f"{version}); run `cgw ingest` to upgrade it",
                    file=sys.stderr,
                )
                return 1
            if version < SCHEMA_VERSION:
                # A read-only reader cannot upgrade, and the older views lack this build's
                # columns: say so instead of failing mid-report.
                print(
                    f"{db_path} is schema version {version}, this cgw needs {SCHEMA_VERSION};"
                    " run `cgw ingest` or restart the cgw service to upgrade it",
                    file=sys.stderr,
                )
                return 1
            found = query_sessions(
                store, since=since, project=args.project, model=args.model, limit=args.limit
            )
            lines = render_sessions(store, found, verbose=args.verbose)
        except sqlite3.DatabaseError as exc:
            print(f"cannot read the session data in {db_path}: {exc}", file=sys.stderr)
            return 1
    if not found:
        print(lines[0])
        print("no sessions match" if args.since or args.project or args.model else "no sessions")
        return 0
    for line in lines:
        print(line)
    return 0


def _impact(db_path: Path, args: argparse.Namespace) -> int:
    try:
        since = parse_since(args.since) if args.since else None
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    if not db_path.exists():
        print(f"no database at {db_path}; run `cgw watch` and `cgw ingest` first", file=sys.stderr)
        return 1
    try:
        store = Store(db_path, read_only=True)
    except (sqlite3.DatabaseError, RuntimeError, OSError) as exc:
        print(f"cannot read {db_path}: {exc}", file=sys.stderr)
        return 1
    with store:
        try:
            version = store.schema_version()
            if version < SCHEMA_VERSION:
                print(
                    f"{db_path} is schema version {version}, this cgw needs {SCHEMA_VERSION};"
                    " run `cgw ingest` or restart the cgw service to upgrade it",
                    file=sys.stderr,
                )
                return 1
            results = analyse_impact(
                store,
                kind=args.kind,
                key_glob=args.key,
                since=since,
                min_n=args.min_n,
                include_suspect=args.include_suspect,
                new_sessions_only=args.new_sessions_only,
            )
        except sqlite3.DatabaseError as exc:
            print(f"cannot read the flag and request data in {db_path}: {exc}", file=sys.stderr)
            return 1
    for line in render_impact(results, verbose=args.verbose):
        print(line)
    return 0


def _status(db_path: Path, *, line: bool) -> int:
    """Exit 0 when the collector is running, else 1. With ``--line``, stdout always gets one line,
    even on failure, so a status bar shows *why* rather than going blank."""
    color = line and not os.environ.get("NO_COLOR")
    now = datetime.now(UTC)
    found = read_status(db_path, now)
    if isinstance(found, Unavailable):
        if line:
            print(fail_line(found.short, color=color))
        else:
            print(found.long, file=sys.stderr)
        return 1
    if line:
        print(render_line(found, now, color=color))
    else:
        for text in render_status(found, now):
            print(text)
    return 0 if is_active(found, now) else 1


def _backup(db_path: Path, args: argparse.Namespace) -> int:
    try:
        info = backup_sqlite(
            db_path,
            args.directory,
            scrub=scrub_identifying_text if args.scrub else None,
            keep=args.keep,
        )
    except (BackupError, OSError) as exc:
        print(f"backup failed: {exc}", file=sys.stderr)
        return 1
    print(info.path)
    return 0


def _ingest(db_path: Path, *, full: bool) -> int:
    projects = Path.home() / ".claude" / "projects"
    try:
        stats = run_ingest(projects, db_path, full=full)
    except IngestAlreadyRunning:
        print("ingest: already running", file=sys.stderr)
        return 1
    except ProjectsDirNotFound as exc:
        print(exc, file=sys.stderr)
        return 1
    print(
        f"ingest: {stats.rows_written} rows written, {stats.files_opened} of "
        f"{stats.files_seen} files read, {stats.skipped_records} records skipped, "
        f"{stats.ties} ties, {stats.moved} moved"
    )
    w = stats.writers
    if stats.writers_failed:
        print("writers: rebuild failed (see log)")
    else:
        print(
            f"writers: {w.passes} passes (cli {w.cli}, desktop {w.desktop}, "
            f"headless {w.headless}), "
            f"{w.ambiguous_kind} ambiguous kind, {w.ambiguous_version} unresolved version, "
            f"{w.flaps} flaps"
        )
    return 0


def _install_unit(*, db_path: Path | None, force: bool) -> int:
    exec_path = shutil.which("cgw") or Path(sys.executable).with_name("cgw")
    try:
        written = install_unit(exec_path=exec_path, db_path=db_path, force=force)
    except UnitExists as exc:
        print(exc, file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"cannot write the unit files: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {written} and the ingest and backup units beside it")
    print("enable them with:")
    print("    systemctl --user daemon-reload")
    print("    systemctl --user enable --now cgw")
    print("    systemctl --user enable --now cgw-ingest.timer cgw-backup.timer")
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
