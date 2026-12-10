# claude-growthbook-watcher

Watches Claude Code's server-pushed GrowthBook feature flags and the user's model/effort settings
on this machine, logs every change with what most likely caused it, and collects data to infer what
opaque flags (e.g. `tengu_velvet_hammer_*`) actually do. For Rich, who wants to know when Anthropic
or an app silently changes how his sessions run. Goal metric: every change to a tracked key is
logged within seconds, with an attribution, and nothing is missed while the service runs.

## Commands

```bash
uv sync                                          # setup
uv run cgw watch                                 # run the collector in the foreground
uv run cgw report                                # change timeline
uv run pytest -q                                 # test
uv run ruff check . && uv run ruff format --check .   # lint
systemctl --user status cgw                      # the installed service
```

## Architecture

- **Sources** (read-only): `~/.claude.json` (flag cache `cachedGrowthBookFeatures`, its fetch time
  `cachedGrowthBookFeaturesAt` — epoch **milliseconds**, `cachedExperimentData`,
  `unpin*LaunchEffort` keys) and the user `settings.json` (`model`, `effortLevel`,
  `autoCompactWindow`, `switchModelsOnFlag`, the whole `modelSettings` subtree, and `env` names
  matching `MODEL|EFFORT|THINK|BUDGET|REASON`). `~/.claude/settings.json` is a symlink into
  `<dotfiles repo>`; resolve it. `cachedFeatureFlags` duplicates
  `cachedGrowthBookFeatures` exactly, so only the latter is tracked, plus one synthetic
  `meta.mirror_diverged` boolean. See `docs/adr/0002-flattening-and-tracked-keys.md`.
- **Collector** (`cgw watch`, systemd user service): inotify on each source's parent directory
  (Claude Code replaces files by rename), debounced. On change: extract, flatten, diff against the
  last stored state, write events. Falls back to polling if inotify is unavailable.
- **Extract** (pure functions): source JSON → flat `{"key.sub": value}` of tracked keys. Only
  non-empty objects recurse. Empty `{}`/`[]` and `false`/`null` are kept as values (the flag-watch
  hook learned this the hard way). A non-empty array is one leaf, not one leaf per index: all 24
  array-valued flags are membership lists. 1,750 flags flatten to 2,095 keys.
  A literal `.` in a key name is escaped (`a.b` → `a\.b`) so it cannot collide with a nested path.
  A tracked container that is present but not an object raises `MalformedSource`: treating a
  truncated read as `{}` would wipe the state. The watch loop must catch it and skip the burst.
- **Diff** (pure): type-strict, so `0` → `false` is a change; floats compare on their JSON form so
  `NaN` equals itself. Arrays are compared as multisets — a reorder is not a change — but stored in
  the order seen.
- **Attribution**: flag changes with a new fetch time → `server` plus the Claude Code version.
  Settings changes → auditd record for the write (pid, exe) when the audit rule is installed;
  else a matching `/model` or `/effort` command in session transcripts near that time; else
  `unknown`.
- **Store**: SQLite at `~/.local/share/claude-growthbook-watcher/cgw.db`. Tables: `state` (last
  flat state per source) and `events` (ts, source, key, old, new, cc_version, fetched_at,
  attribution, detail). Diffs only, not full snapshots per write. In `events`, an absent key is
  SQL `NULL` and a `null` value is the text `'null'`; the two must stay distinguishable.
  `$CGW_DB` overrides the path (tests use it). Connections come from `sqlite_setup.py`, vendored
  from the Organon `sqlite-connection-setup`; readers open `mode=ro`, so `cgw report` never blocks
  or is blocked by `cgw watch`.
- **Report** (`cgw report`): timeline of events, filterable by key pattern and time.
- Later stages: per-session metrics from transcripts, flag-string diffs between Claude Code
  binaries, flip clustering and before/after comparisons. See `docs/STATUS.md`.

## Non-negotiables

- Never writes `~/.claude.json` or any other Claude Code file. Read-only toward every source:
  Claude Code rewrites these files concurrently, and a write could corrupt the user's state.
- Must work without auditd; audit attribution is used when present, never required.

## Conventions

- Stdlib first (`sqlite3`, `json`, `argparse`); the only runtime dependency is `inotify_simple`.
- Extract/diff/attribution logic is pure and unit-tested with fixture JSON; I/O stays in thin
  `watch`/`store` layers.
- Times are stored as UTC ISO-8601; reports show local time.

## Where things are

- Current state and next step: `docs/HANDOFF.md`
- History and phase log: `docs/STATUS.md`
- Decisions: `docs/adr/`
