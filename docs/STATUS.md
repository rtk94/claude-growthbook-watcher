# Status

## Phases

1. **Collector** (done, running as a service, real changes observed): `cgw watch` + SQLite event log + `cgw report` timeline, systemd
   user unit, auditd attribution when the rule exists. Also: add `model` to claude-config's
   flag-watch hook.
   - Stage A (done): `extract`, `diff`, `store`.
   - Stage B (done): `sources`, `version`, `attribute`, `transcripts`, `watch`, `cli`.
   - Stage C (done): `report`, `unit`, service enabled and verified live.
2. **Behavior data**: per-session metrics from `~/.claude/projects/**/*.jsonl` (model, effort,
   tokens, tool calls, turns, compactions, errors), joined to the flag state at session start.
3. **Inference** (in progress): flip clustering, before/after comparisons with sample sizes,
   flag-string diffs between Claude Code binaries.
   - Flip clustering and before/after (`cgw impact`, ADR 0007): built, merged, and starved of data.
   - Flag-string diffs between binaries: not started.

## Log

- 2026-12-09: scaffolded (template, uv package, ADR 0001). Origin: claude-config PR #1 flag-watch hook.
- 2026-12-09: stage A — `extract`/`diff`/`store` with 67 fixture tests. Reading the live sources
  corrected four assumptions (ADR 0002): `cachedFeatureFlags` duplicates `cachedGrowthBookFeatures`,
  the fetch time is epoch milliseconds, 124 of 1,750 flags are objects or arrays, and
  `settings.json` has no top-level `effortLevel` but does have `switchModelsOnFlag`. Verified
  read-only against the real 299 KB `~/.claude.json`: 2,095 tracked keys, 4 ms, exact round-trip.
- 2026-12-09: stage A review (reviewer agent) found two real bugs — `meta.mirror_diverged` used a
  plain `!=` and so missed the `1`/`true` divergence it exists to catch, and the transaction test
  injected its failure before any write, so it passed against a commit with no transaction at all.
  Both fixed, both now covered by tests proven to fail against the old behaviour. Also fixed from
  that review: NaN compared on its JSON form, dotted key names escaped, malformed sources raise
  instead of wiping state, connections vendored from the Organon, state rows written only where
  they differ (a no-op commit of 2,095 keys now rewrites 0 rows in 4 ms). 96 tests.
- 2026-12-10: stage B — collector loop, CLI, attribution. Both ADR 0001 unknowns resolved from the
  real system: the Claude Code version is the basename of `~/.local/bin/claude`'s symlink target
  (2.1.341, no process spawn), and auditd is absent (`ausearch` not installed, service inactive),
  so transcript matching is the live path and audit is detection-only. Found and fixed a real
  debounce bug: non-matching inotify events (the temp file of Claude Code's own atomic write) fell
  through and fired a pass mid-burst — three passes per burst instead of one, and in production the
  flags watch directory is `$HOME`, which churns constantly. Verified on a copy of the real 300 KB
  `~/.claude.json`: a bool flip, a nested change, `{}` → populated and a list membership addition
  all recorded in one pass as `server` with cc=2.1.341, while a list reorder and an untracked
  `numStartups` bump in the same write produced nothing. 168 tests.
- 2026-12-10: stage B review (reviewer agent) found six bugs, all fixed: `cgw watch` never ran a
  startup pass, so `startup_gap` was dead code in the service and a change made while it was down
  was dated as if it had just happened; the fetch-time cache was empty at every process start, so
  the first flag change after a restart was always labelled a server push (now a `fetched_ms`
  marker in the store); `if not stored` conflated "never seen" with "no tracked keys", swallowing
  the first change on a fresh machine (now a `seen` marker); a pass that skipped an unreadable
  source dropped the burst, which for settings could stay stale indefinitely (now re-armed, with a
  cap); a source directory missing at startup was skipped silently and never retried; and `cgw
  --db X watch` silently wrote to the default database, because argparse re-applies subparser
  defaults. Also: the transcript tail now expands backwards until it covers the match window,
  after the review measured real `/model` entries buried deeper than 64 KB.
  The review also showed two of my tests passed under mutation. Both rewritten and mutation-checked
  — one had been defeated by the kernel coalescing identical inotify events, the other by the churn
  ending before the loop stopped. Re-verified on a copy of the real file: a down-time change is
  caught by the startup pass as `startup_gap` with no false server claim, and a genuine push while
  running is `server`. 180 tests, stable over three runs.
- 2026-12-10: stage C — `cgw report` (timeline by local day, `--key`/`--source`/`--since`/`--limit`,
  `-v` detail, read-only connection) and `cgw install-unit`. The unit sets `ReadOnlyPaths` for
  `~/.claude.json`, `~/.claude` and the dotfiles directory the settings symlink really points
  into, checked with `systemd-analyze verify --user`: clean. install-unit deliberately
  does not enable or start the service, and refuses to overwrite an edited unit without `--force`.
  Verified `cgw report` against really-recorded events: the `startup_gap` and `server` changes from
  the stage B run render correctly, and a missing database is a clear message, not a traceback,
  and is not created. 230 tests. **Not done: the service is not installed or enabled on this
  machine**, so nothing has been observed running under systemd across a reboot.
- 2026-12-10: stage C review found a destructive bug of my own making: `unit_path()` preferred
  `$XDG_CONFIG_HOME` over its explicit `home` argument, so with that variable set the test suite
  wrote into the real `~/.config/systemd/user/cgw.service` and `test_force_*` overwrote it.
  Explicit `home` now wins, the unit tests delete the variable, and the case is pinned by a test
  that runs the suite with it set. Also fixed: `install-unit` embedded `args.db` rather than the
  effective path, so with `$CGW_DB` set the service would have written one database while the
  report read another; `cgw report --limit -1` and a corrupt or newer-schema database raised
  tracebacks instead of a sentence; an unparsable stored timestamp took the whole report down;
  `ExecStart` did not quote paths containing a space or escape `%`; the unit file was written
  non-atomically; and re-installing from a different location accused the user of editing it.
  `test_filters_by_time` only asserted the wanted row was present, so it passed with the filter
  removed — now it, `--source` and `--limit` all have an excluded row, each mutation-checked.
  248 tests. `systemd-analyze verify --user`: clean.
- 2026-12-10: service installed and enabled (`systemctl --user enable --now cgw`), verified live:
  it starts, records a baseline (2089 flag keys, 17 settings keys), survives a restart without
  re-baselining or emitting spurious events, and leaves both sources untouched. `%h` expands
  correctly in the running unit (`ReadOnlyPaths=-$HOME/.claude.json -$HOME/.claude
  -<settings symlink target>`, with `$HOME` expanded), and a transient unit with those same properties shows
  all three source paths read-only inside the namespace while the database directory stays
  writable — checked with `test -w`, so nothing was written to prove it.
  **Not yet observed: a real change recorded while running under systemd.** Detection itself is
  proven against real data in the foreground; forcing one here would mean writing a source file,
  which this project must never do, so it waits for Anthropic or Rich to change something. The
  flag set moved three times during this session (2095 -> 2096 -> 2089 keys), so it should not
  wait long.
  Noted for later: the service logs only real changes at INFO, so a healthy watcher and a wedged
  one look alike in the journal. A periodic heartbeat line would fix that.
- 2026-12-10: cleanup — a stray `cgw.service` written into the real `~/.config/systemd/user/` by
  the pre-fix `unit_path()` bug (`ExecStart=/x/cgw`, a pytest temp path in `ReadOnlyPaths`) was
  found and replaced by the real unit. It had never been enabled, so it never ran.
- 2026-12-10: first real changes observed under systemd, closing the stage C gap. At 01:26 a
  server push changed 132 flag keys (added, removed and flipped, including a nested
  `tengu_wobbly_petal.sdkHosts`), all attributed `server` with the advanced fetch time and
  cc=2.1.341, logged as one pass. At 01:31 a `/model` switch (`claude-opus-5` -> `opus`) was
  recorded as `command`, matched to its transcript entry 1.09 s before the write. Both seen via
  `cgw report -v` and the journal; the service ran untouched throughout.
- 2026-12-10: published to GitHub (`rtk94/claude-growthbook-watcher`) as a rewritten export of
  `main` built by `scripts/publish.sh`: noreply identity, private strings replaced in every file
  and message, then a leak scan over every file, path, message and identity, which refuses binary
  files and fails closed. Forgejo stays the private working copy and is never rewritten. A review
  found a fail-open scan, an unscanned binary path and an unguarded delete; all fixed, and each
  failure path was exercised with a no-op stand-in for the rewrite tool. Verified: two dry runs
  produced the same head commit, the published `main` equals it, and a fresh clone from GitHub
  scans clean with only the noreply identity on all 13 commits.
- 2026-12-10: Phase 2 design accepted (ADR 0003): per-request facts from transcripts, joined to
  the flag log by watermark; task notifications counted separately from turns; request config
  and a `cgw backup` command in stage C; a 15-minute ingest timer.
- 2026-12-10: Phase 2 stages A and B (branch `feat/session-metrics`, not yet merged). Stage A:
  `cgw ingest` turns transcripts into per-request facts (schema v2). Stage B: collector runs with a
  60 s heartbeat, `state_at`/coverage, watermark views and `cgw sessions` (schema v3). Two review
  rounds per stage. The real bugs they found: injected text (command output, wake prompts,
  reminders) counted as prompts; a startup pass that skipped the flag cache recorded the gap as
  quiet; a failed run row was never retried; tie resolution was arbitrary (86 of 203 right, now
  203 of 203); the flag join was O(requests x events). Verified on copies of the live database:
  counts equal an independent survey (20,002 requests, 21,981 tool calls), a repeat ingest reads
  0 files, `state_at` at the log start gives the 2,089-key baseline and replaying 660 events
  reproduces the current state, sessions between pushes get the right watermark, a foreground
  `cgw watch` writes a run row and advances its heartbeat, transcripts are byte-identical. Not yet
  observed: the heartbeat under systemd, which needs the merge and the deploy order in
  `CLAUDE.local.md`.
- 2026-12-10: GitHub became the main repository; the private forge keeps the pre-release history
  as an archive. Phase 2 stages A and B were replayed onto GitHub's history, merged as #10 and
  deployed: the service upgraded the live database to schema v3 on restart, the heartbeat advanced
  under systemd, and the first live ingest read 330 files in 7 s. `scripts/publish.sh` is replaced
  by `scripts/leak_scan.py`, run on every PR in CI (generic patterns) and by an opt-in pre-push
  hook with private literals. Its first full-history run found that merge commits made through
  GitHub's web and API carry the account's email as author (#8, #9, #10), which the export had
  never been exposed to.
- 2026-12-10: Phase 2 stage C (branch `feat/stage-c`): request settings from `api-request`
  records (schema v4, re-read on upgrade), `cgw backup` adapted from the Organon's SQLite online
  backup (consistent under a writer, integrity-checked, atomic, 0600, `--keep` rotation, `--scrub`
  into separately named copies), and ingest (15 min) and backup (daily) timers from `install-unit`.
  Real data caught what the tests and review missed: `safeguards` lives under `params`, not at the
  top (the parser and the test builder shared the wrong guess); a `--full` re-read never refreshed
  stored rows, so parser fixes never reached old data; once refresh existed, split records of one
  response overwrote each other in record order (now merged column by column), and repeat re-reads
  reported phantom writes (15 on the real tree, now 0). Verified on copies of the live database:
  counts equal the survey (20,235 requests, 22,226 tool calls), 225 requests carry a safeguards
  count, 46 distinct request configs and 41 sessions that changed configs mid-session, backups
  restore at v4 and the scrubbed copy holds no home path or private string at the byte level.
- 2026-12-10: Phase 2 stage C merged (#12) and deployed. The installed tool was upgraded from
  `main` and the service restarted: the live database upgraded from schema v3 to v4 and the
  heartbeat resumed under the new run. `install-unit` wrote the ingest and backup units; both
  timers are enabled. A manual first ingest re-read all 336 files (the v4 offset reset): 16,397
  rows, 0 records skipped, 20,280 requests, 22,263 tool calls, 46 distinct request configs, 225
  requests with a safeguards count, peak memory 859 MB. The first timer-driven run at 15:45 read
  1 file, wrote 56 rows and peaked at 16 MB in 0.1 s. The first `cgw-backup` run wrote a 0600
  gzip that restores at v4 and passes `integrity_check`.
- 2026-12-10: flag flapping traced to two clients, not the server. Claude Desktop's bundled Claude
  Code and the CLI share `~/.claude.json` but are served different flag sets, so each hourly fetch
  undid the other's: 28 large "server" passes alternated strictly between two sets. Confirmed with
  a controlled repeat on one account (both 2.1.341): Desktop wrote 69 changes, the CLI's next fetch
  reversed 68 of them exactly, Desktop's next fetch made 68 again. ADR 0004 and #16 add
  `client_switch` (a pass undoing at least 5 changes, and at least half its own, of a pass in the
  last 6 h) and list the running clients on every flag event. Under the service sandbox every
  `/proc/<pid>/exe` read fails with EACCES, so the scan falls back to `cmdline` (found by the
  review, reproduced with `systemd-run`). Replayed against the real log: 26 of 38 passes become
  `client_switch`; events recorded before the deploy keep their `server` label. Verified live:
  Desktop's 23:21 UTC fetch was recorded as 68 `client_switch` events naming the pass it undid and
  `clients: cli ?, desktop 2.1.341`. All 216 `tengu_velvet_hammer_*` events so far are these
  flips (6 keys per pass: `true` in the CLI's set, `false` in Desktop's), not server changes.
  Also fixed `cgw sessions` wording (#14). Released as v0.2.0, the first tag; the pinned install
  from the tag was checked in a throwaway environment.
- 2026-12-10: after v0.2.0. The journal no longer says "the rest to server" for a pass of only
  client switches (#20), and `cgw --version` exists (#22). ADR 0005 and #24 (closes #21) attribute
  settings changes made through Claude Code's own prompts. The 19:47 UTC change of every
  `modelSettings.*.autoCompactWindow` from `"auto"` to 1000000 was logged `unknown`: the user had
  accepted a startup prompt, and the transcript holds no record of it. Two findings shaped the
  design. Claude Code keeps per-account lists of who was asked and who answered
  (`lowerAutoWindow*` in `~/.claude.json`); cgw now tracks their lengths only, as source
  `prompts`, and a window change within 15 s of an answer is `prompt`. And Claude Code creates a
  session's transcript at its first prompt (40 of 40 recent files within 1 s), so a startup change
  cannot be explained when it is recorded: an `unknown` settings change is held 5.5 min and
  refined to `prompt` or `session_start` (a Claude Code process started in the 10 min before, and
  a first prompt within 5 min after). Refinement is the one update to stored events: `unknown`
  only, once, keeping the detail. Two reviews: the first caught that a startup pass would match
  an answer and an edit made days apart; the second that "edit a setting, then launch claude"
  would have matched, hence the launch condition (process start times from `/proc/<pid>/stat`,
  readable inside the sandbox). Verified on copies of the real files (10 window changes →
  `prompt`, no account id in the database) and by replay: the 19:47 change resolves to
  `session_start` (launch 80 s before, first prompt 33 s after), while a control and an
  edit-then-launch shape resolve to nothing. Deployed at `cbc7f30`: the `prompts` baseline holds 4
  counts and wrote no events. Not yet seen live: a real `prompt` or `session_start`.
- 2026-12-11: per-client flag state (ADR 0006, #19; branch `feat/per-client-flag-state`). Each flag
  pass gets a writer profile, meaning a client kind from a fixed 12-flag signature (velvet_hammer
  excluded) plus a version found from launches, the running clients or the nearest state. Changes
  are diffed per profile, so `server` means "changed since that profile's previous fetch". The
  derived tables `flag_writers` and `client_flag_changes` (schema v5, no offset reset) are rebuilt
  on every ingest, and stored events are never rewritten. The views gain `client_*` columns,
  `cgw sessions` shows the client's own flags and `cgw report -v` names writers.
  Validated on the real log (to 04:26 UTC): all 51 states assigned 12–0, none ambiguous, 0
  unresolved versions. The 4,013 events stored as `server` become 228 per-profile `server`
  changes and 2 flaps, none on velvet_hammer. A newly launched CLI 2.1.345 explained the 21:52 and
  04:26 "server" passes, and 265 CLI requests now get the CLI's set instead of Desktop's.
  Reviews found and fixed:
  - a baseline row that could collide with a pass and break every later ingest;
  - reads that were not one snapshot;
  - a rebuild that grew superlinearly (a year: ~6–11 min → 4.5 s);
  - view SQL that grew to ~12 min at a year (→ 7.9 s);
  - an untested v4→v5 view upgrade;
  - `cgw sessions` crashing on a not-yet-upgraded v4 db.
  The optimised writer was checked against the reviewed one: identical on the live log, on 4×
  tiled and on 3,000 random logs. Known slow spot, not from this change: `session_metrics` takes
  ~67 s at a synthetic year (mostly `session_base`). Follow-ups: #26 (accounts), #27
  (`clientDataCacheSlots`).
- 2026-12-11: status line (#34, #35). `cgw status [--line]`: collector alive (latest run's
  heartbeat within 120 s, the coverage views' rule; exit 0 iff running), per-client `server`
  changes in 24 h, the newest one, `unknown` causes in 7 days. `cgw-statusline`: the same line,
  cached 30 s per database, stdlib-only fast path (18–24 ms hit, ~55 ms refresh; `cgw` itself
  starts in ~95 ms); always one line, exit 0. claude-config's `statusline.sh` calls it, and its
  `install.sh` now installs cgw, writes the units and enables them (`--check` reports drift).
  Reviews found and fixed: a locked db read as "old schema", a shared temp file in the cache
  snippet, an impossible-pid temp name that crashed before printing (also fixed in the Organon
  crash-safe-files entry), the cache not keyed by database, a killed refresh giving two lines,
  and an upgrade left running without a restart.
- 2026-12-11: `cgw impact` (ADR 0007, #37 to #40). Compares CLI requests before and after each
  `server` change group, in (model, effort, main/subagent) strata with at least 30 requests and 3
  sessions per side, interval from a bootstrap over sessions. A group is judged as a whole: its
  largest standardised shift (`z`) must beat the same statistic in every placebo, and `shifted`
  needs 9 placebos (beating k exchangeable placebos has chance 1/(k+1) under no effect). Groups of
  20 or more keys, or that mostly undo a nearby group, are marked `suspect`: they look like account
  switches (#26), unproven. A placebo is one state split at a no-change pass, one per state.
  Reviews found and fixed:
  - a per-cell placebo rule that called noise `shifted` in 15 to 19 of 20 groups (now a group-level
    maximum);
  - placebos with more sessions than the real group, or duplicated, inflating false positives to
    44% and 31% (now excluded; `scripts/impact_null_sim.py` reproduces the rates);
  - a placebo design that assumed a no-change pass separates before from after (it does not);
  - a session counted as new when a prompt preceded its first request;
  - paths no test reached (placebos in `analyse`, the command options, the `--since` scope).
  Live result, read-only: 39 cli groups, 36 `insufficient`, 3 `suspect`; no stratum has 3 sessions
  on each side and each version has at most 2 placebo splits, so nothing can be judged yet.
  Follow-ups: #31 (slow `session_metrics`), fact 4 (do running sessions re-read flags?), #26, #27.
