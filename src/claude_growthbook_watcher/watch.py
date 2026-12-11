"""The collector: extract, diff and record, plus the inotify loop that drives it.

Claude Code replaces its files by rename, so the watches sit on each source's parent directory,
not on the file. Writes come in bursts (``~/.claude.json`` is rewritten many times per session),
so a burst is debounced into one pass over the final contents.
"""

import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from .attribute import (
    DEFAULT_WINDOW,
    REVERSAL_WINDOW,
    Attribution,
    attribute_flag_change,
    attribute_settings_change,
    audit_available,
    find_reversal,
)
from .clients import ClientScan, describe_clients, running_clients
from .diff import Change, diff_states
from .extract import FLAGS, PROMPTS, SETTINGS, MalformedSource
from .prompts import PROMPT_PASS_DETAIL, match_prompt
from .sources import Source, SourceUnavailable, read_json, resolve_sources
from .store import Store
from .transcripts import recent_command_events
from .version import claude_code_version

log = logging.getLogger(__name__)

#: Quiet period after the last filesystem event before a pass runs.
DEFAULT_DEBOUNCE = 1.0

#: Used when inotify is unavailable.
DEFAULT_POLL_INTERVAL = 5.0

#: How often the run row's ``alive_at`` is advanced. Coverage trusts a run for twice this after
#: its last heartbeat (``flagstate.GRACE``).
DEFAULT_HEARTBEAT = 60.0

#: Longest a tracked change may wait while other activity keeps arriving. The flag cache lives in
#: $HOME, which is busy, so an unlucky stream of unrelated events must not defer a pass forever.
DEFAULT_MAX_WAIT = 5.0

#: How long to block when nothing is pending, so `stop` is noticed promptly.
_IDLE_TICK = 0.2

#: How often to retry watches for a source directory that did not exist yet.
_REWATCH_INTERVAL = 5.0

#: How many times one burst may be retried after an unreadable source, before giving up and
#: waiting for the next write. Without a cap, a permanently missing file is a busy loop.
MAX_SKIP_RETRIES = 3
STARTUP_NOTE = "startup: first seen when the collector started"


class Collector:
    """One pass over the sources: read, extract, diff against stored state, write events."""

    def __init__(
        self,
        store: Store,
        sources: list[Source],
        home: Path | None = None,
        clients: Callable[[], ClientScan] | None = None,
    ) -> None:
        self.store = store
        self.sources = sources
        self.home = Path.home() if home is None else home
        self._clients = clients
        self._fetched_ms: dict[str, int | None] = {}
        #: Incremented once per pass, so tests (and the journal) can tell a pass that found
        #: nothing from a pass that never ran.
        self.passes = 0
        #: Names of the sources the last pass could not read (missing, half-written, malformed).
        self.last_skipped: frozenset[str] = frozenset()
        self._skipped_now: set[str] = set()
        self._skipped = False
        self._retries = 0

    def collect_all(self, startup: bool = False) -> int:
        """Collect every source. Returns the number of events written."""
        self.passes += 1
        self._skipped = False
        self._skipped_now = set()
        try:
            return sum(self.collect(source, startup=startup) for source in self.sources)
        finally:
            self.last_skipped = frozenset(self._skipped_now)

    def should_retry(self) -> bool:
        """Whether the last pass skipped a source and is worth repeating.

        A source read can land mid-rename; the burst's events are already consumed by then, so
        without this the change waits for the next unrelated write — which for settings, written
        a few times a month, can mean staying stale indefinitely.
        """
        if not self._skipped or self._retries >= MAX_SKIP_RETRIES:
            return False
        self._retries += 1
        return True

    def refresh_sources(self) -> None:
        """Re-resolve the sources, picking up a settings symlink that now points elsewhere."""
        self.sources = resolve_sources(home=self.home)

    def collect(self, source: Source, startup: bool = False) -> int:
        """Collect one source, skipping it entirely if it cannot be read or parsed.

        A source that is missing, half-written or malformed leaves the stored state untouched:
        treating it as empty would record thousands of "removed" events and destroy the baseline.
        """
        try:
            doc = read_json(source.path)
        except SourceUnavailable as exc:
            log.debug("skipping %s: %s", source.name, exc)
            self._skipped = True
            self._skipped_now.add(source.name)
            return 0
        try:
            new_state = source.extract(doc)
        except MalformedSource as exc:
            log.warning("skipping %s, it looks half-written: %s", source.name, exc)
            self._skipped = True
            self._skipped_now.add(source.name)
            return 0

        self._retries = 0
        stored = self.store.load_state(source.name)
        changes = diff_states(stored, new_state)
        now = datetime.now(UTC)
        # Only the flag cache's fetch time means anything; the prompts source reads the same file.
        fetched_ms = _fetched_ms(doc) if source.name == FLAGS else None

        if not self._seen(source):
            # First time we have seen this source: record the baseline, do not invent events for
            # state that simply did not exist yet. Keyed on a marker, not on the state being
            # empty: a source can legitimately have no tracked keys yet, and treating that as
            # "never seen" swallowed the first real change.
            self.store.commit(
                source.name,
                new_state,
                [],
                ts=now.isoformat(),
                markers=self._markers(source, now, fetched_ms),
            )
            self._fetched_ms[source.name] = fetched_ms
            log.info("baseline for %s: %d keys", source.name, len(new_state))
            return 0

        if not changes:
            # Logged at debug because this is the common case: ~/.claude.json is rewritten many
            # times per session for keys we do not track. Without it there is no way to tell a
            # working watcher from a silent one.
            log.debug("%s: no tracked change among %d keys", source.name, len(new_state))
            self._remember_fetch(source, now, fetched_ms)
            return 0

        attribution = self._attribute(source, now, fetched_ms, startup=startup)
        detail, overrides = attribution.detail, {}
        if source.name == FLAGS:
            detail, overrides = self._flag_details(attribution, changes, now, startup=startup)
        elif source.name == SETTINGS:
            overrides = self._prompt_overrides(attribution, changes, now, startup=startup)
        self.store.commit(
            source.name,
            new_state,
            changes,
            ts=now.isoformat(),
            cc_version=claude_code_version(home=self.home, flags_doc=doc),
            fetched_at=_iso_from_ms(fetched_ms),
            attribution=attribution.kind,
            detail=detail,
            markers=self._markers(source, now, fetched_ms),
            overrides=overrides,
        )
        self._fetched_ms[source.name] = fetched_ms
        rest = len(changes) - len(overrides)
        kinds = "/".join(sorted({kind for kind, _ in overrides.values()}))
        if overrides and not rest:
            log.info("%s: %d change(s), all attributed to %s", source.name, len(changes), kinds)
        elif overrides:
            log.info(
                "%s: %d change(s), %d attributed to %s, %d to %s",
                source.name,
                len(changes),
                len(overrides),
                kinds,
                rest,
                attribution.kind,
            )
        else:
            log.info(
                "%s: %d change(s), attributed to %s", source.name, len(changes), attribution.kind
            )
        return len(changes)

    def _flag_details(
        self, attribution: Attribution, changes: list[Change], now: datetime, *, startup: bool
    ) -> tuple[str, dict[str, tuple[str, str | None]]]:
        """The running clients for every flag event, and ``client_switch`` for the changes that
        undo a recent pass (ADR 0004). Only a ``server`` pass is checked: a reversal explains a new
        fetch, so a change without one stays as it was attributed."""
        # Looked up at call time, so a test can replace the module's scanner.
        scan = self._clients() if self._clients is not None else running_clients()
        clients = describe_clients(scan)
        detail = f"{attribution.detail}; {clients}" if attribution.detail else clients
        if attribution.kind != "server":
            return detail, {}
        earlier = self.store.query_events(source=FLAGS, since=(now - REVERSAL_WINDOW).isoformat())
        reversal = find_reversal(changes, earlier, now)
        if reversal is None:
            return detail, {}
        note = f" ({STARTUP_NOTE})" if startup else ""
        switch = ("client_switch", f"{reversal.detail}{note}; {clients}")
        return detail, dict.fromkeys(reversal.keys, switch)

    def _prompt_overrides(
        self, attribution: Attribution, changes: list[Change], now: datetime, *, startup: bool
    ) -> dict[str, tuple[str, str | None]]:
        """``prompt`` for the settings changes that answering a Claude Code prompt explains
        (ADR 0005). Only when nothing better was found: a matched command stands. Never in the
        startup pass: everything it finds gets the same timestamp, so a 15 s window would match
        an answer and an edit made days apart."""
        if startup or attribution.kind != "unknown":
            return {}
        recent = self.store.query_events(source=PROMPTS, since=(now - DEFAULT_WINDOW).isoformat())
        if not recent:
            return {}
        overrides: dict[str, tuple[str, str | None]] = {}
        for change in changes:
            found = match_prompt(change.key, now, recent)
            if found is not None:
                overrides[change.key] = (found.kind, found.detail)
        return overrides

    def _seen(self, source: Source) -> bool:
        return self.store.get_marker(f"seen.{source.name}") is not None

    def _markers(self, source: Source, now: datetime, fetched_ms: int | None) -> dict[str, str]:
        markers = {f"seen.{source.name}": now.isoformat()}
        if fetched_ms is not None:
            markers[f"fetched_ms.{source.name}"] = str(fetched_ms)
        return markers

    def _remember_fetch(self, source: Source, now: datetime, fetched_ms: int | None) -> None:
        """Persist a fetch time even when nothing we track changed, so the next change after a
        restart is judged against the real previous value."""
        previous = self._last_fetched(source)  # read before overwriting the cache
        self._fetched_ms[source.name] = fetched_ms
        if fetched_ms is not None and previous != fetched_ms:
            self.store.commit(
                source.name,
                self.store.load_state(source.name),
                [],
                ts=now.isoformat(),
                markers=self._markers(source, now, fetched_ms),
            )

    def _last_fetched(self, source: Source) -> int | None:
        """The previous fetch time: from this process if it has one, else from the store."""
        if source.name in self._fetched_ms:
            return self._fetched_ms[source.name]
        stored = self.store.get_marker(f"fetched_ms.{source.name}")
        if stored is None:
            return None
        try:
            return int(stored)
        except ValueError:
            return None

    def _attribute(
        self, source: Source, now: datetime, fetched_ms: int | None, *, startup: bool
    ) -> Attribution:
        if source.name == FLAGS:
            result = attribute_flag_change(self._last_fetched(source), fetched_ms)
        elif source.name == PROMPTS:
            result = Attribution(kind="prompt", detail=PROMPT_PASS_DETAIL)
        else:
            result = attribute_settings_change(
                now,
                commands=recent_command_events(now, home=self.home),
                audit=audit_available(),
            )
        if not startup:
            return result
        # Found during the startup pass, so it happened while the service was not running. Keep a
        # real attribution when there is one; otherwise say plainly that time is unaccounted for.
        note = STARTUP_NOTE
        if result.kind == "unknown":
            return Attribution(
                kind="startup_gap", detail=f"{note}; {result.detail or 'no cause found'}"
            )
        return Attribution(kind=result.kind, detail=f"{result.detail} ({note})")


def watch_loop(
    collector: Collector,
    *,
    debounce: float = DEFAULT_DEBOUNCE,
    stop: threading.Event | None = None,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    max_wait: float = DEFAULT_MAX_WAIT,
    heartbeat_interval: float = DEFAULT_HEARTBEAT,
) -> None:
    """Watch the sources until ``stop`` is set. Falls back to polling without inotify.

    Records a ``collector_runs`` row and advances its ``alive_at`` from this thread: a sqlite
    connection belongs to the thread that made it, so no timer thread may write.
    """
    stop = threading.Event() if stop is None else stop
    beat = _Heartbeat(collector, heartbeat_interval)
    try:
        import inotify_simple
    except ImportError:  # pragma: no cover - inotify_simple is a declared dependency
        log.warning("inotify_simple unavailable, polling every %.1fs", poll_interval)
        _poll_loop(collector, stop, poll_interval, beat)
        return

    flags = (
        inotify_simple.flags.CLOSE_WRITE
        | inotify_simple.flags.MOVED_TO
        | inotify_simple.flags.CREATE
        | inotify_simple.flags.DELETE
    )
    with inotify_simple.INotify() as notifier:
        watched: set[Path] = set()
        _add_watches(notifier, collector, flags, watched)
        if not watched:
            log.warning("no source directory exists yet, polling every %.1fs", poll_interval)
            _poll_loop(collector, stop, poll_interval, beat)
            return

        # One pass before waiting, so a change made while the service was down is recorded as the
        # gap it is. Without it `startup_gap` never fired in the service and such a change was
        # only picked up by the next unrelated write, then dated as if it had just happened.
        beat.startup_pass()

        # A startup pass that had to skip a source is retried like any later pass.
        pending_since: float | None = time.monotonic() if collector.should_retry() else None
        last_rewatch = time.monotonic()
        while not stop.is_set():
            beat.maybe()
            # Wait a short tick so `stop` is honoured promptly; once a tracked file has been
            # touched, wait out the quiet period instead, so one burst becomes one pass.
            timeout_ms = int((debounce if pending_since else _IDLE_TICK) * 1000)
            events = notifier.read(timeout=timeout_ms)
            now = time.monotonic()
            names = {source.path.name for source in collector.sources}
            if any(event.name in names for event in events):
                pending_since = pending_since or now
            if events and pending_since and now - pending_since < max_wait:
                # Only a genuinely quiet read ends the debounce. Claude Code writes a temp file
                # and renames it, so the events for one change include names we do not track;
                # treating those as quiet fired a pass in the middle of every burst.
                continue
            if pending_since:
                pending_since = None
                beat.after_pass(ok=_safely(collector.collect_all))
                if collector.should_retry():
                    # A source was unreadable, probably read mid-rename. Re-arm so this burst is
                    # tried again instead of waiting for the next unrelated write.
                    pending_since = time.monotonic()
                continue
            if now - last_rewatch >= _REWATCH_INTERVAL and len(watched) < _wanted_dirs(collector):
                # A source directory that did not exist at startup, or a settings symlink that
                # now points somewhere else.
                last_rewatch = now
                collector.refresh_sources()
                if _add_watches(notifier, collector, flags, watched):
                    beat.after_pass(ok=_safely(lambda: collector.collect_all(startup=True)))


def _wanted_dirs(collector: Collector) -> int:
    return len({source.watch_dir for source in collector.sources})


def _add_watches(notifier, collector: Collector, flags: int, watched: set[Path]) -> bool:
    """Add a watch for every source directory that exists and is not watched yet."""
    added = False
    for source in collector.sources:
        directory = source.watch_dir
        if directory in watched:
            continue
        if not directory.is_dir():
            log.warning("cannot watch %s for %s yet: not a directory", directory, source.name)
            continue
        notifier.add_watch(str(directory), flags)
        watched.add(directory)
        added = True
        log.info("watching %s for %s", directory, source.name)
    return added


def _poll_loop(
    collector: Collector, stop: threading.Event, interval: float, beat: "_Heartbeat"
) -> None:
    first = True
    while not stop.is_set():
        if first:
            beat.startup_pass(startup=False)  # the polling loop never marked its first pass
            first = False
        else:
            beat.after_pass(ok=_safely(collector.collect_all))
        beat.maybe()
        stop.wait(min(interval, beat.interval))


class _Heartbeat:
    """The loop's ``collector_runs`` row: opened at start, advanced every ``interval`` seconds.

    Every database call is guarded: losing the run row or a heartbeat must never stop collection.
    A failed ``start_run`` is retried from the heartbeat tick.
    """

    def __init__(
        self, collector: Collector, interval: float, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.collector = collector
        self.interval = interval
        self._clock = clock
        self.run_id: int | None = None
        self._before: int | None = None  # event id the startup count is measured from, if owed
        self._start_run()
        self._last = clock()

    def _start_run(self) -> None:
        try:
            self.run_id = self.collector.store.start_run()
        except Exception:  # noqa: BLE001 - losing the run row must not stop collection
            log.exception("could not record the collector run")

    def startup_pass(self, *, startup: bool = True) -> None:
        """The startup pass; the number of flag events it wrote goes on the run row.

        The count stays unknown (NULL) while the flags source could not be read: a quiet count
        would claim the gap before this run held no flag change. A later pass that does read flags
        fills it in (``after_pass``), counting the events written since the run began.
        """
        store = self.collector.store
        try:
            before = store.latest_event_id()
        except Exception:  # noqa: BLE001
            log.exception("could not read the event log before the startup pass")
            before = None
        ok = _safely(lambda: self.collector.collect_all(startup=startup))
        if self.run_id is None or before is None:
            return  # nothing to record on, or nothing to measure from
        self._before = before
        self.after_pass(ok=ok)

    def after_pass(self, *, ok: bool) -> None:
        """Record the owed startup count once a pass has read the flags source."""
        if self._before is None or self.run_id is None:
            return
        if not ok or "flags" in self.collector.last_skipped:
            return
        store = self.collector.store
        try:
            store.set_startup_flag_events(self.run_id, store.count_flag_events_after(self._before))
        except Exception:  # noqa: BLE001
            log.exception("could not record the startup pass result")
            return
        self._before = None

    def maybe(self) -> None:
        """Advance ``alive_at`` (or retry the run row) if the interval has passed. Never raises."""
        now = self._clock()
        if now - self._last < self.interval:
            return
        self._last = now
        if self.run_id is None:
            # A run row made late has no startup count: it would not describe the real start.
            self._start_run()
            self._before = None
            return
        _safely(lambda: self.collector.store.heartbeat(self.run_id))


def _safely(work) -> bool:
    """A collector crash must not kill the service: log it and keep watching. True if it ran."""
    try:
        work()
    except Exception:  # noqa: BLE001 - deliberate catch-all around one pass
        log.exception("collection pass failed")
        return False
    return True


def _fetched_ms(doc: dict) -> int | None:
    from .extract import fetched_at_ms

    return fetched_at_ms(doc)


def _iso_from_ms(value: int | None) -> str | None:
    if value is None:
        return None
    return datetime.fromtimestamp(value / 1000, tz=UTC).isoformat()
