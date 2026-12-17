# Handoff: 2026-12-16

## Where things stand
`cgw impact` is released as v0.4.0 (tagged and published 2026-12-11; ADR 0007 accepted; PRs #37 to
#41). For each
`server` flag change of a client kind it compares CLI requests before and after, per
(model, effort, main/subagent) stratum, with a session bootstrap, and judges the whole group
against placebos. It cannot judge anything yet: on 2026-12-16 the live log read 146 cli groups, 104
`insufficient` and 42 `suspect`. At release no stratum had 3 sessions on each side and no version
more than 2 of the 9 placebo splits that `shifted` needs. That is a data shortage, not a bug; the
output shows the counts.

Since then, both live since 2026-12-17 (the tool still reports 0.4.0; the version was not bumped):
- PR #45 (schema v6): #31's quadratic `session_metrics`. The cause was `flag_passes_during`.
- PR #48 (schema v7): headless runs (`claude -p`) are their own client kind (#47, ADR 0006 amendment).
Pre-upgrade copies of the database are beside the live one (`cgw.pre-v6.*`, `cgw.pre-v7.*`).

## Verified vs built
- Verified:
  - #48 live: `server` changes credited to Desktop fell from 807 to 311 for the same history, all 7
    headless passes have the right version, no other pass changed its label, events unchanged.
  - #31 live: the database went v5 to v6 at the service restart, no restarts or errors since, one
    ingest through its unit succeeded, and `flag_passes_during` is equal for all 243 sessions whose
    span had not grown since the pre-v6 copy. Synthetic year: about 2 s, was 339 s.
  - 1,425 tests pass, ruff and the leak scan clean; four independent reviews, each followed by
    mutation checks that the fixes' tests kill.
  - Live, read-only: at release, `uv run cgw impact` in 0.6 s, 39 cli groups; the three `suspect` groups are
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
    The CLI was headless, which has its own flag set (see the correction below and #47).
    Not shown: that the in-memory flags came from that fetch, an interactive session, a failed
    fetch falling back to the cache, the 16 non-reversing changes.
- Built, not verified:
  - Any `unchecked`, `no_evidence` or `shifted` verdict on real data: none has ever been produced.
  - ADR fact 4, mid-session half: whether a *running* session re-reads flags from the cache
    (Test B, below, is running; no result yet).
  - Whether a split inside one state is exchangeable with a change between two states.

## Next step
Decide on the two proposals below (neither is started), then stop adding inference machinery.
1. Write `docs/flags.md` from "What the flags do" below, and post the negative result on #2.
2. Separate the two flag sides (#26) by the flags themselves, with no account id. In a trial on the log
   this cut CLI change rows from 2,679 to 866. History can be rebuilt, so waiting loses nothing.

## What the flags do (2026-12-17)
- Reading the CLI binary does not work: 2.1.351 holds flag names only in a table of loose strings, not
  in readable code. Of the 481 flags with a `server` change, 42 are named there and 2 are explained by
  the message they sit in (`auto_mode_config`, `delegated_quail`). `velvet_hammer` was not found as plain text.
- 25 of the 481 carry readable settings or wording. 456 are bare switches or numbers: unknown.
- `cgw impact` will not fill the gap soon: 149 CLI groups against 44 CLI sessions in a week.
- Readable so far (`tengu_` omitted). Confirmed by a CLI message: `auto_mode_config` (auto mode settings,
  with a circuit breaker), `delegated_quail` (rollout of a hosted model list). From their text:
  `steady_plum` (dialog offering a lower default effort), `hushed_lark_text` (reminder to update the
  user), `swift_lynx` (cloud credit promotion, ended). Guesses from names and values:
  `ultrareview_awareness` (where ultrareview is mentioned), `agile_glade` (per-operation sampling rates).

## Then
- Re-run `cgw impact -v` once the log has weeks of traffic; look for groups with 3 or more
  sessions per side, then for 9 placebos. Try `--new-sessions-only` beside the default.
- Rest of #31: `cgw sessions --since 24h` takes about 1.25 s at a synthetic year, target < 1 s (0.3 s
  on the live log). The view computes every session before the date filter applies. Low urgency.
- #27 `clientDataCacheSlots`.
- Reddit post draft (path in `CLAUDE.local.md`); could mention `cgw impact`.

## Correction to Test A (found 2026-12-17)
All three Test A launches were headless. Their passes vote `cli=2 desktop=9`, unlike an interactive CLI
(`cli=10` to `12`) or Desktop (`desktop=11` or `12`). So Test A compares Desktop with a *headless* CLI:
"two sets 258 keys apart" below is about those two, not about the interactive CLI. What stands: a
newly started CLI usually refetches about 0.2 s after launch, before its first request. Not always:
one of four headless runs on 2026-12-17 made no fetch and used the 22 s old cache.

## Two flag sides (#26)
251 keys differ between two sets that do not follow the client kind. All 79 Desktop passes are on one
side, all 7 headless passes on the other, CLI passes on both. Two accounts are in use on this machine
and would explain it; not proven. One interactive CLI changed sides between two hourly refetches
(2026-12-17 00:35 and 01:34 UTC) with no `/login` in its transcript, around the time Desktop was
signed in to the other account. Most of Test A's 258 keys are this split. Untested idea: a Desktop
sign-in changes the flags of a running CLI at its next refetch.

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

## Test B, second run (mid-session re-read)
Started 2026-12-17 03:29:47 UTC: interactive `claude` 2.1.351 in tmux `cgwB` (pid 760361), one warm-up
prompt at 03:30:02, then idle. Its own fetch is stamped 03:29:48.075, flag set `af8c105353`. Files
are in `~/.cache/cgw-factfour/`: `probe2.py`, log `probeB2.log` (tmux `cgwProbe`, ends by itself
after 8 h, about 11:30 UTC). The probe logs opens, names each writer by the pid in Claude Code's temp
file name, and after each rewrite logs the fetch time and a hash of the whole flag set.

Desktop could not be used (sign-in was down), so another client supplied the foreign set: a headless
CLI 2.1.348 on the same login. UTC times, 2026-12-17:
- 03:34:21 control prompt to `cgwB`, cache still holding its own set.
- 03:34:41.877 fetch by the headless CLI (pid 775733): set `4bb04e1f11`, 53 tracked changes.
- 03:34:50 test prompt to `cgwB`. `cgwB` wrote nothing to `~/.claude.json` for either prompt, and the
  foreign set stayed in the cache (another CLI rewrote the file at 03:34:58 and kept it).
- `request_configs` is identical for the warm-up, control and test requests (`6f78fc5192610eab`). This
  proves nothing about memory: none of the 53 changes is known to affect those fields. The headless
  request's `thinking_display` was `omitted` against `updates`, but
  `flags.tengu_thinking_display_updates` was `false` in both sets, so it is not a marker.

Seen since: another interactive CLI (pid 35032) refetched at 03:38:18 and replaced the foreign set with
its own, so a running session does overwrite the cache. `cgwB` had not refetched by 04:30 UTC, an hour
after its launch. It and the probe were left running (the probe ends about 11:30 UTC).
To finish: `grep -n "tmp.760361" ~/.cache/cgw-factfour/probeB2.log | tail`. Writes after 03:30:03 would
be its refetch; none by the end means an idle session may not refetch. Then clean up:
`tmux kill-session -t cgwB; tmux kill-session -t cgwProbe`.
Still unknown: which flags a running session holds in memory. No visible marker flag is known.
Limits: opens are not attributable to a process. Other interactive CLIs were running and can
refetch too: check the pid before crediting `cgwB`. A reboot ends the run.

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
