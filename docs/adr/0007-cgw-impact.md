# 0007. `cgw impact`: before/after request metrics around a flag change, with its limits stated

Date: 2026-12-11 · Status: accepted · Builds on [0003](0003-session-metrics.md), [0006](0006-per-client-flag-state.md) · Issue #2, #26

All times are UTC.

## Context

Phase 3 asks what an opaque flag does. The evidence we can get is observational: Claude Code
requests logged before a flag changed, against requests logged after. ADR 0006 gives the inputs
(Decision 6). This ADR decides how to compare them without claiming more than the data supports.

Four facts from the live log (to 2026-12-11T19:13) shape the design:

1. **Changes come in groups.** 60 `server` groups (one per `(kind, version, ts)`); 21 change one
   key, the largest changes 43. A flag in a 43-key group cannot be credited with an effect that
   any of the other 42 could have caused.
2. **Some big groups are probably not rollouts.** The group at 2026-12-10 10:17:11 (cli 2.1.341, 42
   keys) and the one at 2026-12-11 17:52:30 (cli 2.1.345, 29 keys) overlap on 16 keys, and 15 of
   those 16 are exact reversals (`tengu_amber_prism` `true` → `false`, then `false` → `true`;
   `tengu_mcp_subagent_prompt` the other way; the same for `tengu_drifting_nova`, `tengu_zesty_cook`
   and the rest). The 19:45:56 group (43 keys) removes the `tengu_swift_lynx` promo keys, which
   read like per-account targeting (a "$100 cloud credit" offer). Two accounts were in use that
   day (#26). This looks like a switch between two accounts' flag sets, not a server push. It is
   **unproven**: nothing recorded which account wrote a pass, and it cannot be recovered
   afterwards.
3. **Samples are lopsided.** Around the 10:17 group there are 25 `cli` requests before it and 239
   after, in 2 model/effort strata. Many groups will have too few requests on one side.
4. **Flags in the cache are not necessarily the flags a running session uses.** The cache is what
   the client last wrote. Whether an already-running process re-reads it, or keeps the values it
   loaded at start, is **unverified**. If it keeps them, "after" requests from sessions started
   before the change carry the old behaviour.

## Decision

### 1. The unit is the change group, never the flag

`cgw impact` compares around one `server` group of `client_flag_changes`. Its output lists every
key in the group. No per-flag verdict is printed for a multi-key group; the wording is "this
change set", not "this flag". A flag gets a per-flag reading only from groups where it changed
alone (21 so far) or from repeated groups with the same key set (not built in the first stage).

### 2. Groups that may be account switches are marked, and excluded by default

A group is `suspect` when either holds:

- it has 20 or more keys; or
- it shares at least 3 keys with another group of the same client kind within 7 days (either
  side), and at least half of those shared keys are exact swaps (old and new exchanged,
  compared type-strictly). The minimum of 3 keeps a one-key flip-flop from marking itself.

All thresholds are guesses from one log; they are constants in one place, and the ADR does not
claim they are tuned. `suspect` groups are skipped unless `--include-suspect`, and are listed with
the reason. #26 (a salted account fingerprint in the profile) replaces this heuristic: once a pass
carries an account, a switch is a `profile_start` and never reaches `server`. Passes before the
fingerprint stay `suspect`-eligible.

### 3. Samples and strata

Per ADR 0006 Decision 6: `requests_flagged` rows with `client_kind = 'cli'`, `client_coverage IN
('observed', 'gap_quiet')`, and the profile's `cc_version`. Before = `client_state_ts` is the
state before the group, after = the state the group wrote.

Comparison is **within strata of `(model, effort)`**, never pooled: a pooled mean would show a
"change" whenever the model mix moved. A stratum is used only if both sides have at least
`--min-n` requests (default 30) spread over at least 3 sessions: with fewer, the session
bootstrap below has nothing to resample and would report a falsely tight interval. A metric
needs the same on its own recorded values (a request without one is skipped for that metric). Strata below that are counted and reported as `insufficient`,
not dropped silently. Requests in the window between the previous fetch and the group's fetch are
in neither side if the state they were served under is ambiguous (the existing `pending` and
`unmapped` coverages already say so).

Main agents and subagents (`agent_id`) are separate strata for tool-call and token metrics: they
differ by an order of magnitude and would swamp any flag effect.

### 4. Metrics

Per request, from `requests` and `tool_calls`: `output_tokens`, `thinking_tokens`, tool calls per
request, `cache_read_tokens / (input + cache_read)`, and `stop_reason` shares. Not request errors
yet: the transcripts we ingest do not store them (unverified; check before promising it).
Skip `input_tokens`: it tracks session age and context size, not flags.

### 5. Uncertainty, and a placebo for the null

For each metric and stratum: the difference in medians (proportions for `stop_reason`) with a 95%
bootstrap interval, resampling **sessions**, not requests, since requests within a session are
not independent. Fixed seed, so the same data gives the same output.

Bare intervals are not enough: a group has many cells (strata x metrics), and some will exclude
zero by chance. Judging each cell against its own placebo counterpart does not fix that: in a
reviewer's simulation of pure noise (36 cells, 3 or 9 placebos; script not kept) 15 to 19 of 20
groups came out `shifted`.
So the **group** is judged, on the largest standardised shift in it.

- Each cell has `z = |delta| / sd`, where `sd` is the standard deviation of the bootstrap
  differences. It puts metrics with different units, and real and placebo comparisons, on one scale.
- **Placebos** are splits of one state at a no-change pass. A request belongs to the *state* of
  its client's flag set, named by `client_state_ts`; a pass that changed nothing for its own
  profile does not start a new state, so it cannot separate a "before" from an "after" by state
  (found while building stage 3). A placebo takes one state of the same profile (kind and
  version), cuts it at the no-change pass that leaves the two halves closest in size, and
  compares the halves with the same function as the real change. A state yields at most one
  placebo, so no two placebos share a request, and the real change's own two states are never
  used, so no placebo shares one with it. A split with an empty half is dropped.
- A placebo counts only if it has every cell the real group has (same stratum and metric), and
  none of those cells has more sessions on either side than the real cell. Its statistic is the
  largest `z` over exactly those cells, so both sides take a maximum over the same number of
  cells. Placebos that are exact copies of one another count once.
- A cell is `shifted` if its interval excludes zero and its `z` is larger than the largest
  placebo statistic. If the placebos are fewer than 9 it is `unchecked`, not `shifted`: beating
  every one of k exchangeable placebos has chance 1/(k+1) under no effect, so 9 is the smallest
  number that gives 10%. A clear cell that does not beat the placebos is `no_evidence`.

**Why the rules on placebos.** The guarantee holds only if the real comparison and each placebo
are exchangeable, and `scripts/impact_null_sim.py` shows where it breaks. It draws every request
from one distribution, so any `shifted` verdict is a false positive; 9 placebos, 6 cells, 150 to
200 groups per row, nominal 10%:

| real sessions / placebo sessions | without the session rule | with it |
|---|---|---|
| 6 / 6 | 8% | 8% |
| 3 / 3 | | 7% |
| 12 / 12 | | 9.5% |
| 4 / 4 | | 11% |
| 6 / 4 | | 5% (placebos with fewer sessions are conservative) |
| 3 / 20 | 44% | 0% (no placebo counts, so `unchecked`) |
| 6 / 20 | 21% | 0% |
| 4 / 6 | | 0% (19% when up to 1.5 times the sessions was allowed) |
| 9 copies of one placebo | 31% | 0% (counts once, so `unchecked`) |

With few sessions the bootstrap standard deviation comes out too small, so `z` is inflated; a
placebo with more sessions than the real group has a better-behaved `z` and loses too easily. A
placebo with fewer sessions is conservative. With equal counts the rate matches the nominal one.
With 36 cells (6 strata x 6 metrics), 9 placebos and equal counts: 7 of 60 groups `shifted` (11.7%, +/- 4%).

Two conditions the code cannot check for itself. Placebos must not share requests with each
other or with the real comparison: overlapping windows behave like the copies above. And the
placebos must come from the same profile (kind and version), as in the list above; same profile
does not make them the same size, since the window between two passes varies. Stage 3 must
select placebos with disjoint request sets, from the same profile, and report how many
placebos were counted out of how many offered.

The comparison itself takes its seed and `--min-n` from options shared by real and placebo
comparisons. The "sessions started after the change" filter (fact 4) applies to the real
comparison, so the caller filters placebo samples the same way. A shift equal to the largest
placebo shift is not `shifted`. Placebos need only `z`, so they may use fewer resamples (200)
than the real comparison (1000): `sd` is noisier but unbiased.

Verdicts per group: `shifted`, `no_evidence`, `insufficient`, `suspect`, `unchecked`. There is no
"caused". The output header says the comparison is observational.

### 6. Command

```
cgw impact [--key GLOB] [--since 7d] [--kind cli|desktop] [--min-n 30] [--include-suspect]
           [--new-sessions-only] [-v]
```

Read-only database, like `cgw report`. Default view: one line per group (local time, profile, key
count, verdict, requests and sessions on each side, strata used and too thin, placebos counted
out of offered), grouped by day, with a one-line summary of the verdicts. `-v` adds the changed
keys (the first 10, values cut at 40 characters), every stratum with its counts, every cell with its interval, `z` and status, and the
placebo detail. `--key` and `--since` choose which groups are shown; the suspect rule still looks
at all groups of the kind. `--new-sessions-only` drops after-requests from sessions that started
before the change, on the real comparison and on every placebo, and the counts shown are those
after the drop.

The pure logic (grouping, suspect rule, stratified comparison, bootstrap, verdict) is in
`impact.py` and takes plain rows. `impact_data.py` holds all the SQL (groups, samples,
placebo splits); `impact_report.py` walks the groups and formats the result. A placebo comparison
is computed once and reused for every group, at 200 resamples against 1,000 for the real one. A
change uses at most the 30 placebos nearest in time.

### 7. Performance gate

`session_metrics` takes about 67 s on a synthetic year (#31). `cgw impact` reads
`requests_flagged`, not `session_metrics`, so it does not wait on #31. Its own cost is checked
against the same synthetic year before release; the target is under 10 s for `--since 30d`.
Measured on synthetic years built by `scripts/synthetic_year.py build` (365 days, about 52 flag
passes and 200 requests a day, as in #31) and timed with `... time DB --since 30d`:

| | first build | now |
|---|---|---|
| realistic change rate (3,205 groups; every comparison too thin to run) | 14 s | 3.2 s |
| long states (191 groups; comparisons run in full) | 21 s | 5.8 s |
| long states, whole year (`--since` not given) | 171 s | 39 s |
| realistic change rate, whole year | | 5.7 s |

Two causes, both fixed. Placebo splits were recomputed for every group (85% of the time at the
realistic rate); they are now made once per version. And every other state of the profile was a
placebo, each needing its own bootstrap; a change now uses at most the 30 nearest in time
(`MAX_PLACEBOS`, chosen before the "no more sessions than the real group" rule, so fewer than 30
may count). A fixed k does not break the 1/(k+1) guarantee; more placebos only make `shifted`
harder to reach, and the nearest in time drift least. On the live log (39 cli groups, 2,890
samples) the command takes 0.6 s.

## Live result at stage 3 (2026-12-11)

`cgw impact` on the live database: 39 cli groups, 36 `insufficient`, 3 `suspect` (the 10:17
UTC, 19:45 UTC and 17:52 UTC groups of 2026-12-10 and 2026-12-11). No group has a stratum with
3 sessions on each side; the most any group has is 2. Each profile has 2 placebo splits at most,
against the 9 that `shifted` needs. So the command cannot yet say anything about any flag. It
reports why (the counts), which is its job until the log has weeks of traffic.

## Alternatives considered

- **Per-flag regression over all requests.** Fits one coefficient per flag. Rejected: the flags
  flip in groups, so the design matrix is nearly collinear, and the coefficients would look
  precise while meaning nothing.
- **Pooled before/after means.** Simplest. Rejected: model mix and subagent share move between
  periods and produce shifts with no flag involved.
- **Request-level bootstrap or t-test.** Rejected: requests inside one session are correlated, so
  intervals come out too narrow.
- **Waiting for #26 before building.** Rejected: the marking in Decision 2 is cheap and removes
  the worst confounder now; #26 then tightens it.
- **Flag-string diffs between Claude Code binaries** (third box of #2). Separate evidence source
  and separate tool; not part of `cgw impact`.

## Consequences

- Most groups will read `insufficient` or `no_evidence`. That is the honest answer on one user's
  traffic, not a defect.
- A real effect confined to one stratum can be hidden by the `min-n` rule. `-v` shows what was
  skipped.
- If running sessions keep their startup flags (fact 4), every "after" sample is diluted by
  requests from older sessions. A first check, before any verdict is trusted: compare `after`
  requests from sessions that started after the group with those from sessions already running.
  If they differ, restrict samples to sessions started after the change.
- The `suspect` thresholds will mislabel some genuine rollouts. Better than the reverse, and
  visible with `--include-suspect`.

## Open questions

- Whether a split of one state is exchangeable with a change between two states. A real change
  may coincide with a new process launch, which brings new sessions, while a split in the middle
  of a state has no such step (unverified how often it happens). `scripts/impact_null_sim.py` assumes exchangeability
  and cannot test it. Unchecked on live data, since no group has enough sessions yet.
- Fact 4: does a running Claude Code process re-read flags from the cache? Needs one controlled
  observation (a live session across a known flag change), or reading the client's behaviour; I
  do not know the answer.
- Whether the stored request fields can show errors or retries at all.
- Whether 30 is a sensible `--min-n`; it is a default to revisit once real strata sizes are seen.

## Implementation plan

Tests first in each stage; fixtures are synthetic rows with invented key names.

1. **Grouping and `suspect`** (`impact.py`, pure): groups from `client_flag_changes` rows;
   reversal and size rules; tests for a reversal pair, a 20-key group, a single-key group.
2. **Stratified comparison** (pure): strata, `min-n`, session-level bootstrap with a fixed seed,
   placebo spread, verdicts; tests including a planted shift, a null, and a lopsided 25-vs-239.
3. **`cgw impact`** (`impact_report.py` + CLI): SQL over `requests_flagged`, read-only; run on a
   copy of the live database and on the synthetic year.
4. **Verify on the live log:** the 10:17 and 17:52 groups read `suspect`; the single-key groups
   produce either a verdict with its sample sizes or `insufficient`; the fact-4 check above.
