# Handoff: 2026-12-16

## Where things stand
`cgw impact` is released as v0.4.0 (tagged and published 2026-12-11; ADR 0007 accepted; PRs #37 to
#41). The installed tool and the `cgw` service run 0.4.0. For each
`server` flag change of a client kind it compares CLI requests before and after, per
(model, effort, main/subagent) stratum, with a session bootstrap, and judges the whole group
against placebos. On the live log it reads 39 cli groups: 36 `insufficient`, 3 `suspect`. It cannot
judge anything yet: no stratum has 3 sessions on each side (most any group has is 2), and each
version offers at most 2 placebo splits against the 9 that `shifted` needs. That is a data
shortage, not a bug; the output shows the counts.

2026-12-16: #31's quadratic `session_metrics` is fixed on branch `perf/session-metrics-31` (schema
v6, views only). The cause was `flag_passes_during`, not `session_base`. A synthetic year reads in
about 2 s instead of 339 s; a migrated copy of the live database gave identical rows. The live
database and the installed service were still v5 / 0.4.0 when this was written.

## Verified vs built
- Verified:
  - 1,425 tests pass, ruff and the leak scan clean; four independent reviews, each followed by
    mutation checks that the fixes' tests kill.
  - Live, read-only: `uv run cgw impact` in 0.6 s, the counts above; the three `suspect` groups are
    the 10:17 and 19:45 UTC groups of 2026-12-10 and 17:52 UTC of 2026-12-11.
  - Performance gate (ADR 0007 Decision 7): on synthetic years from `scripts/synthetic_year.py`,
    `--since 30d` takes 3.2 s (realistic change rate) and 5.8 s (long states, comparisons in full).
    It was 14 s and 21 s before placebo splits were made once and capped at 30 per change.
  - `scripts/impact_null_sim.py` reproduces the ADR's false-positive table (about 10% at equal
    session counts, 0% when placebos are mismatched or duplicated and so excluded).
  - ADR fact 4, session-start half (Test A, 2026-12-13, one trial, headless `claude -p` 2.1.346,
    scratch dir): Desktop passed at 03:03:12 UTC (270 changes). The CLI launched at 03:03:34.98 and
    opened `~/.claude.json` at once, refetched at 03:03:36.19 (255 changes, 239 reversing Desktop's)
    and made its first API request at 03:03:39.34, so the request ran after the CLI's own refetch,
    not on Desktop's set. Probe: inotify OPEN/ACCESS on the file (shows reads, not values).
    Not shown: that the in-memory flags came from that fetch, an interactive session, a failed
    fetch falling back to the cache, the 16 non-reversing changes.
- Built, not verified:
  - Any `unchecked`, `no_evidence` or `shifted` verdict on real data: none has ever been produced.
  - ADR fact 4, mid-session half: whether a *running* session re-reads flags from the cache
    (Test B, below, is set up; result not in yet).
  - Whether a split inside one state is exchangeable with a change between two states.

## Next step
After the #31 PR merges: upgrade the installed tool and restart `cgw` (commands in
`CLAUDE.local.md`) *before* any v6 build write-opens the live database. Until then do not run
`uv run cgw ingest` or `uv run cgw watch` from a checkout: the installed 0.4.0 refuses v6.

Left of #31: `cgw sessions --since 24h` takes about 1.25 s at a synthetic year, target < 1 s; the
view computes every session before the date filter applies.

## Then
- Re-run `cgw impact -v` once the log has weeks of traffic; look for groups with 3 or more
  sessions per side, then for 9 placebos. Try `--new-sessions-only` beside the default.
- Fact 4 mid-session (Test B): idle interactive CLI in tmux session `cgwB`, probe log at
  `/tmp/claude-1000/s/780848915802/scratchpad/probeB.log` (scratchpad; copy results out). See below.
- #26 account fingerprint (replaces the `suspect` heuristic), #27 `clientDataCacheSlots`.
- Reddit post draft (path in `CLAUDE.local.md`); could mention `cgw impact`.

## Test A and B confound: Desktop was on a different account
Rich reported on 2026-12-13 (about 03:13 UTC) that Desktop had been signed in to a different account
than the CLI during these runs; both are on the same account now. The sign-in time is not recorded.
Flag sets differ by account, so the Desktop-vs-CLI differences in Test A (03:03:12) and in Test B's
Desktop pass (03:09:28) may be account differences, not client differences. Test A still shows that
a new CLI refetches within about a second of starting; it does not show that Desktop's set is
what a same-account Desktop writes. Redo both from a Desktop pass made after the sign-in.

Test A rerun (same account, 2026-12-13 03:14:55.99 UTC launch, `claude -p` in scratchpad `testA2`):
the CLI wrote a flags fetch stamped 03:14:56.207 (0.2 s after launch), `cgw` logged a 258-change
pass, first API request at 03:14:57.39. No Desktop pass was logged between 03:12:43 and the launch,
so it is NOT established that the cache held a same-account Desktop set before the CLI started;
the 258 changes only show the pre-launch cache differed from the CLI's set. Writer of the
pre-launch state: read `flag_writers` after the next `cgw ingest`.

Test A, clean run (same account per Rich, 2026-12-13 UTC, `claude -p` 2.1.346, scratchpad `testA3`):
Desktop 2.1.345 fetched at 03:15:53.66 (pass 258 changes, reversing 258 of 258 of the CLI's
03:14:57 pass). CLI launched 03:17:27.91; its fetch is stamped 03:17:28.12 (0.2 s later), pass of
258 changes reversing 258 of 258 of Desktop's, first API request 03:17:29.32 (1.2 s after the
fetch). So on one account Desktop and CLI hold two sets 258 keys apart, the cache held Desktop's
when the CLI started, and the CLI's first request ran on its own refetched set. Caveats: one
headless trial per condition; no flag pass between Desktop's and the launch, but unlogged writes
by other processes (03:16:54, 03:17:04) were not ruled out as touching the file; values the
session used in memory are inferred from timing.
Test B so far: `cgwB` (pid 241515) wrote nothing after 03:08, through two Desktop passes (03:09:28
other account, 03:15:53 same account) and one more prompt. Not yet judged: its next hourly refetch.

Test B ended early: Rich rebooted at about 03:55 UTC on 2026-12-13, before `cgwB`'s hourly refetch
(due about 04:07). Up to then `cgwB` had written nothing since 03:08. Result: inconclusive, not
negative. Probe logs are kept in `~/.cache/cgw-factfour/`. To redo: start a fresh interactive CLI in
tmux, wait through one hourly refetch with the probe running, and see whether a Desktop pass in
between survives it.

## Test B protocol (mid-session re-read)
Started 2026-12-13 03:07 UTC: interactive `claude` in tmux `cgwB` (cwd scratchpad `testA`), one
warm-up prompt sent, now idle; its start-up refetch was the 03:07:59 pass. Probe (inotify OPEN,
MOVED_TO, CLOSE_WRITE on `~/.claude.json`, 3 h, ends about 06:07 UTC) logs to `probeB.log`.
1. Wait for a Desktop pass (`cgw report -v --since 1h`; `flag_writers.kind='desktop'`), or trigger
   one by opening Desktop's Code tab.
2. Without touching the session, see whether the idle CLI opens or rewrites the file on its own and
   whether a CLI pass undoes Desktop's within minutes (an idle session still refetches hourly, so
   judge by lag after Desktop's pass, not by the pass alone).
3. Then send the session one more prompt and compare its request's joined flag set and
   `request_configs` with the warm-up's (`cgw sessions -v`).
4. Clean up: `tmux kill-session -t cgwB`; the probe exits by itself.
Limits: the probe shows reads, not which process or what was done with the values.

## Open questions / blockers
- None blocking.
- Do stored request fields show errors or retries at all? The ADR's metric list leaves them out.
- The 9 `unknown` settings events (2026-12-10 14:47:13) were Rich's own edit; they show as `9?`
  until 2026-12-17.

## Gotchas learned this session
- A pass that changes nothing for its profile does not start a new state: later requests keep the
  older `client_state_ts`. Compare states, not passes; a placebo is one state split at such a pass.
- The first placebo rules were wrong in ways tests missed (noise read `shifted` 15 to 19 times in
  20; 44% with unequal session counts). Check any new rule with `scripts/impact_null_sim.py`.
- Mutation checks by `sed` can silently change nothing: compare the file to a backup before
  trusting a "survived".
- `AGENTS.md` is at 149 of its 150 lines; new content needs a cut elsewhere.
- Rich merges the PRs; sync `main` with `git pull --ff-only` afterwards.
- `gh release create --target` needs the full commit SHA, not a short one.
- Piping `cgw report`, `sessions` or `impact` into `head` prints a `BrokenPipeError` traceback.
  Existing behaviour, not fixed; worth a small issue.
