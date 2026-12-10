"""The collector: extract, diff and record, plus the inotify loop that drives it.

Claude Code replaces its files by rename, so the watches sit on each source's parent directory,
not on the file. Writes come in bursts (``~/.claude.json`` is rewritten many times per session),
so a burst is debounced into one pass over the final contents.
"""

import logging
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from .attribute import (
    Attribution,
    attribute_flag_change,
    attribute_settings_change,
    audit_available,
)
from .diff import diff_states
from .extract import FLAGS, MalformedSource
from .sources import Source, SourceUnavailable, read_json, resolve_sources
from .store import Store
from .transcripts import recent_command_events
from .version import claude_code_version

log = logging.getLogger(__name__)

#: Quiet period after the last filesystem event before a pass runs.
DEFAULT_DEBOUNCE = 1.0

#: Used when inotify is unavailable.
DEFAULT_POLL_INTERVAL = 5.0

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


class Collector:
    """One pass over the sources: read, extract, diff against stored state, write events."""

    def __init__(self, store: Store, sources: list[Source], home: Path | None = None) -> None:
        self.store = store
        self.sources = sources
        self.home = Path.home() if home is None else home
        self._fetched_ms: dict[str, int | None] = {}
        #: Incremented once per pass, so tests (and the journal) can tell a pass that found
        #: nothing from a pass that never ran.
        self.passes = 0
        self._skipped = False
        self._retries = 0

    def collect_all(self, startup: bool = False) -> int:
        """Collect every source. Returns the number of events written."""
        self.passes += 1
        self._skipped = False
        return sum(self.collect(source, startup=startup) for source in self.sources)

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
            return 0
        try:
            new_state = source.extract(doc)
        except MalformedSource as exc:
            log.warning("skipping %s, it looks half-written: %s", source.name, exc)
            self._skipped = True
            return 0

        self._retries = 0
        stored = self.store.load_state(source.name)
        changes = diff_states(stored, new_state)
        now = datetime.now(UTC)
        fetched_ms = _fetched_ms(doc)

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
        self.store.commit(
            source.name,
            new_state,
            changes,
            ts=now.isoformat(),
            cc_version=claude_code_version(home=self.home, flags_doc=doc),
            fetched_at=_iso_from_ms(fetched_ms),
            attribution=attribution.kind,
            detail=attribution.detail,
            markers=self._markers(source, now, fetched_ms),
        )
        self._fetched_ms[source.name] = fetched_ms
        log.info("%s: %d change(s), attributed to %s", source.name, len(changes), attribution.kind)
        return len(changes)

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
        note = "startup: first seen when the collector started"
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
) -> None:
    """Watch the sources until ``stop`` is set. Falls back to polling without inotify."""
    stop = threading.Event() if stop is None else stop
    try:
        import inotify_simple
    except ImportError:  # pragma: no cover - inotify_simple is a declared dependency
        log.warning("inotify_simple unavailable, polling every %.1fs", poll_interval)
        _poll_loop(collector, stop, poll_interval)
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
            _poll_loop(collector, stop, poll_interval)
            return

        # One pass before waiting, so a change made while the service was down is recorded as the
        # gap it is. Without it `startup_gap` never fired in the service and such a change was
        # only picked up by the next unrelated write, then dated as if it had just happened.
        _safely(lambda: collector.collect_all(startup=True))

        pending_since: float | None = None
        last_rewatch = time.monotonic()
        while not stop.is_set():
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
                _safely(collector.collect_all)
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
                    _safely(lambda: collector.collect_all(startup=True))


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


def _poll_loop(collector: Collector, stop: threading.Event, interval: float) -> None:
    while not stop.is_set():
        _safely(collector.collect_all)
        stop.wait(interval)


def _safely(work) -> None:
    """A collector crash must not kill the service: log it and keep watching."""
    try:
        work()
    except Exception:  # noqa: BLE001 - deliberate catch-all around one pass
        log.exception("collection pass failed")


def _fetched_ms(doc: dict) -> int | None:
    from .extract import fetched_at_ms

    return fetched_at_ms(doc)


def _iso_from_ms(value: int | None) -> str | None:
    if value is None:
        return None
    return datetime.fromtimestamp(value / 1000, tz=UTC).isoformat()
