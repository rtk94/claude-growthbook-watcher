# Changelog

All notable changes are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project aims to follow
[Semantic Versioning](https://semver.org/) once it has tagged releases.

## [Unreleased]

### In progress

- Phase 2: per-session metrics from transcripts (`cgw ingest`, `cgw sessions`), joined to the
  flag state in effect. See [#1](https://github.com/rtk94/claude-growthbook-watcher/issues/1).

## [0.1.0] - 2026-12-10

First public version.

### Added

- `cgw watch`: watches the GrowthBook flag cache in `~/.claude.json` and model/effort settings,
  and logs every change to a local SQLite database, debounced, with a polling fallback.
- Attribution of each change: `server` (flag cache refetched, with the Claude Code version),
  `command` (`/model` or `/effort` in a session transcript), `startup_gap` or `unknown`.
- `cgw report`: change timeline grouped by local day, filterable by key, source, time and count.
- `cgw install-unit`: writes a systemd user unit that mounts Claude Code's files read-only.
