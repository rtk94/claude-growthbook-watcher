# claude-growthbook-watcher

Watches Claude Code's server-pushed GrowthBook feature flags and the user's model/effort settings
on this machine, logs every change with what most likely caused it, and collects data to infer what
opaque flags (e.g. `tengu_velvet_hammer_*`) actually do. For anyone who wants to know when Anthropic
or an app silently changes how their sessions run. Goal metric: every change to a tracked key is
logged within seconds, with an attribution, and nothing is missed while the service runs.

## Commands

```bash
uv sync                                          # setup
uv run cgw watch [--once]                        # collector in the foreground; --once: one pass
uv run cgw report [-v --key 'flags.*' --since 24h]  # change timeline, filtered, attribution detail
uv run cgw status [--line]; uv run cgw-statusline  # alive? + 24h stats; cached line for a status bar
uv run cgw ingest [--full]                       # transcripts -> requests/tool_calls/marks (incremental)
uv run cgw sessions [-v] [--since 24h] [--project G] [--model G]  # per-session metrics + flag state
uv run cgw impact [-v --key G --since 7d --min-n 30]  # observational before/after per flag change
uv run cgw backup DIR [--keep 7] [--scrub]       # online-backup the db to DIR/cgw-<stamp>.db.gz
uv run cgw install-unit                          # write the systemd user units (does not enable)
uv tool install --force --python 3.13 git+file://$PWD@main   # what the service runs; redo after merges
uv run pytest -q; uv run ruff check . && uv run ruff format --check .   # test; lint
python3 scripts/leak_scan.py -- HEAD --not origin/main   # what a push would leak
systemctl --user status cgw                      # the installed service
```

## Architecture

- **Sources** (read-only): `~/.claude.json` (flag cache `cachedGrowthBookFeatures`, its fetch time
  `cachedGrowthBookFeaturesAt` — epoch **milliseconds**, `cachedExperimentData`,
  `unpin*LaunchEffort` keys; source `prompts`: lengths of the `lowerAutoWindow*` lists) and the user
  `settings.json` (`model`, `effortLevel`, `autoCompactWindow`, `switchModelsOnFlag`, the whole
  `modelSettings` subtree, and `env` names matching `MODEL|EFFORT|THINK|BUDGET|REASON`).
  `~/.claude/settings.json` may be a symlink (e.g. into a dotfiles repo); resolve it.
  `cachedFeatureFlags` duplicates `cachedGrowthBookFeatures` exactly, so only the latter is tracked,
  plus one synthetic `meta.mirror_diverged` boolean. See ADR 0002.
- **Collector** (`cgw watch`, systemd user service): inotify on each source's parent directory
  (Claude Code replaces files by rename), debounced. On change: extract, flatten, diff against the
  last stored state, write events. Falls back to polling if inotify is unavailable.
  Only a read with *no* events ends the debounce: one change arrives as several events, some for
  names we do not track (the temp file of an atomic write), and treating those as quiet fired a
  pass mid-burst. `max_wait` caps the deferral, because the flag cache lives in `$HOME`, which
  churns. A source that is missing, half-written or malformed is skipped with the state intact.
  The loop and the store are single-threaded: a sqlite connection belongs to its creating thread.
  The loop runs one pass before waiting, so a change made while the service was down is recorded
  as the gap it is. A pass that had to skip a source re-arms the debounce (capped) instead of
  waiting for the next unrelated write. A source directory that does not exist yet is retried
  every 5 s, which also picks up a re-pointed settings symlink.
- **Extract** (pure functions): source JSON → flat `{"key.sub": value}` of tracked keys. Only
  non-empty objects recurse. Empty `{}`/`[]` and `false`/`null` are kept as values. A non-empty
  array is one leaf (all 24 array flags are membership lists). A literal `.` in a key name is
  escaped (`a.b` → `a\.b`) so it cannot collide with a nested path.
  A tracked container that is present but not an object raises `MalformedSource`: treating a
  truncated read as `{}` would wipe the state. The watch loop must catch it and skip the burst.
- **Diff** (pure): type-strict, so `0` → `false` is a change; floats compare on their JSON form so
  `NaN` equals itself. Arrays are compared as multisets — a reorder is not a change — but stored in
  the order seen.
- **Attribution**: a flag change with a fetch time that moved *forward* → `server`, unless it undoes
  a pass from the last 6 h → `client_switch` (clients share the cache; ADR 0004). Flag events list
  running clients. `cc_version` is the installed CLI, not the writer. A fetch time going backwards
  is a restored backup. Settings changes → auditd record when available (detection only; ADR 0001);
  else a `/model` or `/effort` entry in a session transcript within 15 s either side; else, per key,
  a prompt marker that grew within 15 s → `prompt` (source `prompts`, ADR 0005); else `unknown`,
  held 5.5 min and refined (`refine.py`, the only event update) if an answer, or a launch before and
  a first prompt after, shows up. At startup: a real cause, else `startup_gap`.
- **Transcripts**: the tree is ~1.1 GB, so only files whose mtime is near the change are opened,
  starting with their last 64 KB and reading further back only until the match window is covered
  (cap 4 MB): a fixed tail lost real `/model` entries. A tail read's first partial line is dropped,
  unless the cut lands exactly on the newline.
- **Store**: SQLite at `~/.local/share/claude-growthbook-watcher/cgw.db`. Tables: `state` (last
  flat state per source) and `events` (ts, source, key, old, new, cc_version, fetched_at,
  attribution, detail). Diffs only, not full snapshots per write. In `events`, an absent key is
  SQL `NULL` and a `null` value is the text `'null'`; the two must stay distinguishable.
  `meta` also holds markers written in the same transaction: `seen.<source>` (so a source with no
  tracked keys is not mistaken for one never seen) and `fetched_ms.<source>` (so the first change
  after a restart is judged against the real previous fetch time, not called a server push).
  `$CGW_DB` overrides the path (tests use it). Connections come from `sqlite_setup.py`, vendored
  from the Organon `sqlite-connection-setup`; readers open `mode=ro`, so `cgw report` never blocks
  or is blocked by `cgw watch`.
- **Report** (`cgw report`): timeline oldest first, grouped by local day, filterable by
  `--key` glob, `--source`, `--since` (`30m`, `24h`, `7d`, a date, or a full timestamp) and
  `--limit`. `-v` adds the attribution detail, the Claude Code version and the fetch time. Opens
  the database read-only, so it never blocks the service and never creates a database by looking
  for one. A bare `--since` date means local midnight, since that is the day the reader means.
- **Unit** (`cgw install-unit`): writes `~/.config/systemd/user/cgw.service` plus oneshot
  `cgw-ingest` and `cgw-backup` services with timers (15 min, daily), and prints the `systemctl
  --user enable` lines; it never enables or starts anything itself. Files are checked before any is
  written. The units set `ReadOnlyPaths` for `~/.claude.json`, `~/.claude` and the real directory behind the
  settings symlink, as kernel-level defence in depth for the read-only rule, and embeds the
  effective database path so the service cannot write one database while `cgw report` reads
  another. Units carry a marker line: one we wrote is replaced, one we did not is never touched
  without `--force`. Customise with a drop-in (`systemctl --user edit cgw`), not in place.
  Units run whichever `cgw` ran `install-unit`: use a `uv tool install` of `main`, never this
  checkout (editable `.venv`: a restart runs the checked-out branch, and a branch's migration
  would leave `main`'s code refusing the live database).
  `unit_path()` takes an explicit `home` over `$XDG_CONFIG_HOME` (else tests write real units).
- **Session metrics** (`cgw ingest`, ADR 0003 stage A; schema v2): `records.py` (pure, one parsed
  transcript record → facts: ids, counts, names, enum codes only, never text), `times.py`
  (`utc_iso`, the one stored timestamp form), `ingest.py` (walk `~/.claude/projects/**/*.jsonl`,
  `rb` only; per-file byte offset after the last newline; chunked `BEGIN IMMEDIATE` writes with the
  offset in the same transaction; `flock` on `<db>.ingest.lock`; a deleted file is only marked
  `missing_since`). `Store.write_facts` upserts by natural key (`message.id`, `tool_use.id`, record
  `uuid`): the earliest `ts` wins, then the smaller session id, so file order never matters; a same-ts
  copy of the same session is merged (NULL never overwrites, else max). Tables `sessions`, `requests`, `tool_calls`, `tool_results`, `marks`, `transcript_files`,
  `collector_runs`, `tie_alternatives`. User text that Claude Code injects
  (`local-command-stdout`, `system-reminder`, `wake`, ... a fixed list) is a mark of kind
  `injected`, not a `prompt` (ADR 0003 amendment). `cgw ingest` prints `ties` and `moved` (copies
  of one fact in several sessions); a missing projects directory is an error (exit 1), never "all
  files deleted". An interrupted file stores NULL size/mtime so the next run resumes.
- **Flag join** (ADR 0003 stage B; schema v3: a stage A database upgrades on the next write-open).
  `flagstate.py` (pure): `state_at(current, events_after)` undoes events newest first;
  `coverage(ts, runs)` is `before_log`/`observed`/`gap_quiet`/`gap_changed`/`down`. `cgw watch`
  writes a `collector_runs` row at start, the flag events its startup pass wrote, and a 60 s
  `alive_at` heartbeat from the loop's own thread (only the latest run is trusted 120 s past it;
  an earlier run ends at its own `alive_at`). `views.py` holds the SQL views `flag_passes`,
  `requests_flagged`, `session_metrics`, `session_model_metrics`; watermarks and coverage are computed there, never stored, and mirror
  `flagstate.coverage`. `cgw sessions` (`sessions_report.py`) reads them read-only. After each
  ingest `Store.resolve_ties` gives a copy held by several sessions at one ts to the session whose
  earliest record is earliest (smaller id on equal starts), from `tie_alternatives`.
- **Request config and backup** (ADR 0003 stage C; schema v4, resets offsets like v3):
  `records._api_request` → `request_configs` (model, limits, effort, thinking, sorted betas, edit
  *types*, `safeguards_count`, `config_hash`); betas and types must look like identifiers;
  `account`, `keep` and `safeguards` contents are never read. Takes part in tie resolution.
  `backup.py` (Organon `sqlite-online-backup`): snapshot, integrity check, gzip, 0600, rename,
  prune (scrubbed copies rotate apart). The db directory must stay writable (WAL `-shm`), so the
  backup unit never locks it.
- **Per-client flag state** (ADR 0006; schema v5 to v7): `writers.py` (pure) names each pass's
  writer profile: kind `cli`, `desktop` (12-flag signature) or `headless` (`claude -p`, own table,
  read first), plus version. `server` = changed since that profile's last fetch, `flap` = undone
  within 10 min. `cgw ingest` rebuilds `flag_writers` and `client_flag_changes` (events never
  rewritten); views add `client_*` columns. Later: STATUS.md.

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
- Decisions: `docs/adr/` (`cgw impact`: 0007, modules `impact*.py`; `shifted` needs 9 placebos)
