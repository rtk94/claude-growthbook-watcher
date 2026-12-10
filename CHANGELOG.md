# Changelog

All notable changes are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project aims to follow
[Semantic Versioning](https://semver.org/) once it has tagged releases.

## [Unreleased]

### Added

- `cgw ingest`: reads Claude Code session transcripts incrementally into per-request facts
  (tokens, tool calls, compactions, API errors, retries, refusals). Stores ids, counts and names
  only, never text, and never writes to the transcripts.
- `cgw sessions`: per-session metrics with the flag state each session started under.
- Collector runs with a 60 s heartbeat, so the database knows when the watcher was running and a
  flag state is only claimed for moments it was observed.
- Database schema version 3. Older databases upgrade automatically on first open by this version.
  An older `cgw` refuses a newer database, so upgrade an installed service before running the new
  version against its database.

### In progress

- Phase 2 stage C: ingest on a timer, request settings, `cgw backup`. See
  [#1](https://github.com/rtk94/claude-growthbook-watcher/issues/1).

## [0.1.0] - 2026-12-10

First public version.

### Added

- `cgw watch`: watches the GrowthBook flag cache in `~/.claude.json` and model/effort settings,
  and logs every change to a local SQLite database, debounced, with a polling fallback.
- Attribution of each change: `server` (flag cache refetched, with the Claude Code version),
  `command` (`/model` or `/effort` in a session transcript), `startup_gap` or `unknown`.
- `cgw report`: change timeline grouped by local day, filterable by key, source, time and count.
- `cgw install-unit`: writes a systemd user unit that mounts Claude Code's files read-only.
