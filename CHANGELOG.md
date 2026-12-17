# Changelog

All notable changes are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project aims to follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed

- `cgw sessions` no longer slows down quadratically as the log grows ([#31]): the
  `session_metrics` view counts a session's flag passes with an index range search. On a synthetic
  year a full read takes about 2 s instead of 339 s; the values are the same. Schema v6 (views only,
  no transcript re-read): upgrade the installed tool and restart the service before a newer build
  opens the database.

### Fixed

- Headless runs (`claude -p`) are a client kind of their own, `headless`, instead of being taken for
  Claude Desktop ([#47], [ADR 0006](docs/adr/0006-per-client-flag-state.md) amendment). On the
  author's log 496 of the 807 `server` changes credited to Desktop were false. `sdk-cli` sessions now
  get their own flag state in `cgw sessions`. The next ingest corrects the history. Schema v7 (views
  only), with the same upgrade order as v6.

## [0.4.0] - 2026-12-11

### Added

- `cgw status [--line]`: whether the collector is running (exit 0 when it is) and what it caught
  lately: per-client `server` changes in 24 hours, the newest one, and `unknown` causes in 7
  days. `cgw-statusline` prints the same line, cached for 30 seconds and read with the standard
  library only, for a status bar (18 to 24 ms on a cache hit). It always prints one line and exits 0.
- `cgw impact` (experimental, [#2], [ADR 0007](docs/adr/0007-cgw-impact.md)): compares CLI
  requests before and after each per-client `server` change, within model, effort and
  main-agent/subagent strata, with a bootstrap over sessions and a placebo check. Verdicts:
  `shifted`, `unchecked`, `no_evidence`, `insufficient` and `suspect`. Options: `--key`,
  `--since`, `--kind`, `--min-n`, `--include-suspect`, `--new-sessions-only`, `-v`. It reads the
  database read-only. On a log of days every change reads `insufficient` (3 sessions per side and
  9 placebos are needed); that is the honest answer, and the output shows the counts.
- `scripts/impact_null_sim.py` (how often noise is called `shifted`) and
  `scripts/synthetic_year.py` (build a synthetic database and time `cgw impact` on it).

### Notes

- No schema change: 0.4.0 reads and writes the same schema v5 database as 0.3.0.
- On a synthetic year, `cgw impact --since 30d` takes 3 to 6 seconds.

## [0.3.0] - 2026-12-11

### Added

- Settings changed by accepting one of Claude Code's own prompts are attributed `prompt`
  instead of `unknown` ([#21]). The first known prompt is the offer to change the auto-compact
  window. A new `prompts` source tracks the length of the lists in `~/.claude.json` where Claude
  Code records who was asked and who answered; the account ids in them are never stored.
- A settings change made after a Claude Code process launched and before that new session's
  first prompt is refined from `unknown` to `session_start` once the session's transcript appears
  (within 5.5 minutes), since Claude Code only creates the transcript at the first prompt. The one
  case where a stored event changes: only `unknown` events, only once, keeping their detail.
- `cgw --version` prints the installed version (long form only: `-v` is `--verbose`).
- Per-client flag state ([#19], ADR 0006). Claude Code clients share one flag cache but are
  served different sets, so each flag pass is now assigned to the client that wrote it (kind and
  version). A `server` change means a change since that same client's previous fetch, which turns
  the alternation between the CLI and Claude Desktop into what it is. `cgw ingest` rebuilds the
  derived tables `flag_writers` and `client_flag_changes`; stored events are never rewritten.
  `requests_flagged` and `session_metrics` gain `client_*` columns, `cgw sessions` shows the
  session's own client's flags, and `cgw report -v` names each pass's writer. Schema v5: upgrade
  the installed tool and restart `cgw` before any v5 build opens the live database.

### Fixed

- The journal said "the rest to server" for a flag pass in which every change was a client
  switch. It now says "all attributed to client_switch", or gives both counts.

## [0.2.0] - 2026-12-10

First tagged release. Adds per-session metrics from Claude Code's transcripts, joined to the
flag log.

### Fixed

- Flag writes from different Claude Code clients were logged as server pushes. Every client
  shares `~/.claude.json` and the server gives each different flags, so the CLI and Claude
  Desktop flipped the cache back and forth hourly. Changes that undo a recent pass are now
  `client_switch`, and every flag event lists the Claude Code clients running ([#15]).
- `cgw sessions` printed "1 passes during" and "(+2 switch)".

### Added

- `cgw ingest`: reads Claude Code session transcripts incrementally into per-request facts
  (tokens, tool calls, compactions, API errors, retries, refusals). Stores ids, counts and names
  only, never text, and never writes to the transcripts.
- `cgw sessions`: per-session metrics with the flag state each session started under.
- Collector runs with a 60 s heartbeat, so the database knows when the watcher was running and a
  flag state is only claimed for moments it was observed.
- Request settings: `api-request` records become `request_configs` rows (model, token limit,
  effort, thinking mode, sorted betas, context-edit types, a config hash). Only identifier-shaped
  values are stored; `account`, `keep` and `safeguards` contents never are (safeguards are counted).
  `cgw sessions -v` lists a session's configs and the betas each later one added or dropped.
- `cgw backup DIR [--keep N] [--scrub]`: a consistent, integrity-checked, gzipped copy made with
  SQLite's online backup, written atomically with mode 0600, newest N kept (default 7). A
  `--scrub` copy is named `cgw-scrubbed-<stamp>.db.gz` and rotated apart from real backups.
  Stale temp files of a crashed run are removed after a day.
- `cgw install-unit` also writes `cgw-ingest.{service,timer}` (every 15 minutes) and
  `cgw-backup.{service,timer}` (daily). The timers are not enabled for you; the command prints
  the line to enable them. The ingest service has a 30 min start timeout, the backup 15 min.
- `ingest --full` now merges into stored rows with the same key, time and session: a NULL never
  overwrites a value and differing values keep the larger, so a message split over several
  records ends up whole whatever their order, and a parser fix reaches rows already ingested (it
  can fill a NULL, not clear a value). An identical re-read writes 0 rows, and `rows_written`
  counts net changes only.
- Database schema version 4. Older databases upgrade automatically on first open by this version.
  The next ingest re-reads every transcript once to pick up request settings. An older `cgw`
  refuses a newer database, so upgrade an installed service before running the new version
  against its database.

## [0.1.0] - 2026-12-10

First public version.

### Added

- `cgw watch`: watches the GrowthBook flag cache in `~/.claude.json` and model/effort settings,
  and logs every change to a local SQLite database, debounced, with a polling fallback.
- Attribution of each change: `server` (flag cache refetched, with the Claude Code version),
  `command` (`/model` or `/effort` in a session transcript), `startup_gap` or `unknown`.
- `cgw report`: change timeline grouped by local day, filterable by key, source, time and count.
- `cgw install-unit`: writes a systemd user unit that mounts Claude Code's files read-only.

[Unreleased]: https://github.com/rtk94/claude-growthbook-watcher/compare/v0.4.0...HEAD
[0.4.0]: https://github.com/rtk94/claude-growthbook-watcher/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/rtk94/claude-growthbook-watcher/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/rtk94/claude-growthbook-watcher/releases/tag/v0.2.0
[#2]: https://github.com/rtk94/claude-growthbook-watcher/issues/2
[#15]: https://github.com/rtk94/claude-growthbook-watcher/issues/15
[#19]: https://github.com/rtk94/claude-growthbook-watcher/issues/19
[#21]: https://github.com/rtk94/claude-growthbook-watcher/issues/21
[#31]: https://github.com/rtk94/claude-growthbook-watcher/issues/31
[#47]: https://github.com/rtk94/claude-growthbook-watcher/issues/47
