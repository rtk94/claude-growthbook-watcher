# Handoff: 2026-12-11

## Where things stand
`cgw impact` is released as v0.4.0 (tagged and published 2026-12-11; ADR 0007 accepted; PRs #37 to
#41). The installed tool and the `cgw` service run 0.4.0. For each
`server` flag change of a client kind it compares CLI requests before and after, per
(model, effort, main/subagent) stratum, with a session bootstrap, and judges the whole group
against placebos. On the live log it reads 39 cli groups: 36 `insufficient`, 3 `suspect`. It cannot
judge anything yet: no stratum has 3 sessions on each side (most any group has is 2), and each
version offers at most 2 placebo splits against the 9 that `shifted` needs. That is a data
shortage, not a bug; the output shows the counts. The schema is still v5.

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
- Built, not verified:
  - Any `unchecked`, `no_evidence` or `shifted` verdict on real data: none has ever been produced.
  - ADR fact 4: whether a running session re-reads flags from the cache.
  - Whether a split inside one state is exchangeable with a change between two states.

## Next step
#31: `session_metrics` is ~67 s on a synthetic year, mostly `session_base`. Fix it before Phase 3
runs over months (`cgw impact` itself does not use it). Reproduce first with
`scripts/synthetic_year.py build DB` under `~/.cache`, then `cgw sessions` against it.

## Then
- Re-run `cgw impact -v` once the log has weeks of traffic; look for groups with 3 or more
  sessions per side, then for 9 placebos. Try `--new-sessions-only` beside the default.
- Fact 4: one controlled observation (a live session across a known flag change).
- #26 account fingerprint (replaces the `suspect` heuristic), #27 `clientDataCacheSlots`.
- Reddit post draft (path in `CLAUDE.local.md`); could mention `cgw impact`.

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
