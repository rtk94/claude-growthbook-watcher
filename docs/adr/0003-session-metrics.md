# 0003. Session metrics: per-request facts from transcripts, joined to the flag log by watermark

Date: 2026-12-10 · Status: accepted · Builds on [0001](0001-stack.md), [0002](0002-flattening-and-tracked-keys.md)

## Context

Phase 2 needs per-session behaviour metrics (model, effort, tokens, tool calls, turns, compactions,
errors) from `~/.claude/projects/**/*.jsonl`, joined to the GrowthBook flag state in effect, so
Phase 3 can compare behaviour before and after a flip. Before deciding anything we surveyed the
real tree read-only on 2026-12-10, with throwaway scripts that print field names and counts only.
Everything below marked **verified** was measured; **inferred** is our best reading, not proven.

**Layout (verified).** 317 files, 1,055 MB, 193,684 lines, 0 unparsable lines.

- 208 `<project>/<session-uuid>.jsonl` — one main session each.
- 101 `<project>/<session-uuid>/subagents/agent-<id>.jsonl` — subagent transcripts. Every record
  in them has `isSidechain: true`, an `agentId`, and the **parent's** `sessionId`. Top-level files
  contain no sidechain records. The existing `transcripts.py` globs `*/*.jsonl` only, so it has
  never looked at these (correctly: `/model` is typed in the main thread).
- 8 under `<session>/subagents/workflows/<wf>/` (7 agent transcripts, 1 `journal.jsonl`).
- Largest file 61 MB, longest line 3.6 MB. Oldest mtime 2026-11-10, exactly 30 days back:
  **inferred** to be Claude Code's default transcript cleanup (`cleanupPeriodDays` is not set).
  Transcripts are deleted; whatever we ingest becomes the only record.

**Records (verified).** 35 `type` values. The ones that carry metrics:

| type | count | what we need from it |
|---|---|---|
| `assistant` | 43,152 | `message.id`, `message.model`, `message.usage`, `message.stop_reason`, content block type/name/id, `effort`, `perTurnEffort`, `requestedModel`, `agentId`, `version`, `entrypoint`, `timestamp`, `sessionId`, `isApiErrorMessage`, `apiErrorStatus`, `apiErrorType`, `thinkingDurationMs`, `requestRef` |
| `user` | 24,693 | tool results (`tool_use_id`, `is_error`), human prompts, `isMeta`, `isCompactSummary`, `origin.kind`, `uuid` |
| `system` | 2,161 | subtypes `compact_boundary` (68), `api_error` (51), `turn_duration` (468), `model_refusal_fallback` (4), `model_refusal_no_fallback` (1) |
| `derived-from` | 51 | `sessions[].{id,type,via}` — the predecessor session; no timestamp, no uuid |
| `cost-state` | 279 | Claude Code's own running totals (`totalCostUSD`, `totalLinesAdded/Removed`, `modelUsage`); no timestamp |
| `api-request` | 15,079 | request config: `params.{model,betas,max_tokens,thinking,context_management,output_config}`; linked to assistant `requestRef` (14,719 of 14,799 ids matched) |

Facts that shape the design:

1. **One API response is split across records.** An assistant record holds one content block
   (43,167 of 43,168). A `message.id` spans 1–30 records, and `usage` and `requestId` are
   identical across all records of a message (15,008 of 15,008 multi-record messages). There are
   19,556 distinct message ids: summing usage per record overcounts tokens about 2.2×.
2. **Effort is recorded per request.** `effort` is on 42,736 of 43,152 assistant records
   (`high` 30,502, `medium` 5,872, `xhigh` 5,863, `max` 505). `perTurnEffort` is non-null on
   32,830. 10 sessions used two effort levels, 12 used two models and 1 used three. `requestedModel`
   equals `message.model` on all 36,259 records that have it. Effort does not need to be inferred
   from settings or `/effort` commands. **What `perTurnEffort` means is not known.**
3. **History is copied into successor sessions.** 13 top-level files begin with 3,399 records
   whose `sessionId` belongs to another session (all before the file's own records). 488 message
   ids appear in more than one session, and in 204 of them the copy is relabelled with the
   *successor's own* `sessionId`, so "only count records whose `sessionId` is the file's" still
   double-counts. Copies are usually re-stamped: 400 of 488 differ in `timestamp` from the other
   copy. **Inferred**: the earliest-stamped copy is the original (the alternative would need a copy
   written before its source).
4. **Timestamps are not in file order** (4,990 backward steps), and the first line usually has none
   (metadata records like `mode`, `last-prompt`). All 123,463 timestamps have the form
   `YYYY-MM-DDTHH:MM:SS.mmmZ`. The event log writes `datetime.isoformat()`
   (`...SS.ffffff+00:00`). The two do not compare correctly as strings.
5. **Sessions outlive flag states.** Span from first to last record: median 0.56 h, p90 13.7 h,
   15 sessions over 24 h, maximum 1,847 h (a resumed session). 4 sessions span two Claude Code
   versions. In the live log, two flag pushes changed 264 keys within 50 minutes.
6. **Errors come in four shapes.** Final API errors are assistant records with model
   `<synthetic>` and `isApiErrorMessage` (52; statuses 429 ×30, 400 ×3, 403 ×2, 401 ×1, none ×16).
   Retries are `system/api_error` (51; `retryAttempt`, `maxRetries`, `error.status` 529 or null).
   Tool failures are `tool_result.is_error` (true 587, false 13,153, absent 5,261). Refusals are
   `stop_reason: refusal` (22) plus `system/model_refusal_*`.
7. **Turns are not one field.** Non-sidechain user records that are not tool results split into
   human prompts (`origin.kind` `human` or absent), task notifications (`origin.kind`
   `task-notification`, 285), peer and auto-continuation messages (all `isMeta`), compact
   summaries (`isCompactSummary`, 68) and slash commands (`<command-name>`, 119). `promptId`
   exists but its distinct count matched a hand-built prompt count in only 110 of 190 sessions, so
   it is not used.
8. **`session_id` (snake case) is not `sessionId`.** They differ on 9,036 records. Only
   `sessionId` is used.
9. **The event log starts later than assumed.** The live database's baseline was written
   2026-12-10 06:17:15 UTC (the earliest `state.updated_at`), not on 12-09; the 12-09 runs went to
   temporary copies. So every transcript older than that has no known flag state.
10. **A full scan is cheap.** JSON-parsing every line of 1,055 MB took 9.0 s. With a byte
    prefilter on the record type, 2.0 s. Both with a warm page cache; cold-cache time is
    unmeasured, because dropping caches needs root.

## Decision

### 1. The unit of storage is the API request, not the session

Store one row per API response (`requests`), one per tool call (`tool_calls`), and one per
discrete session event (`marks`: prompts, compactions, errors). Per-session metrics are SQL
aggregates over those rows, exposed as views.

Phase 3 compares behaviour around flips, and flips arrive hours apart while sessions last up to
weeks: a session-level row cannot say which side of a flip its work fell on. Request rows can be
joined to the flag state at their own timestamp, and they give Phase 3 ~20,000 samples instead
of ~200. All facts across the whole tree come to roughly 45,000 small rows.

### 2. Ownership: each fact has one natural key, and the earliest copy wins

| table | key | source |
|---|---|---|
| `requests` | `message.id` | assistant records, excluding model `<synthetic>` |
| `tool_calls` | `tool_use.id` | assistant content blocks of type `tool_use` |
| `tool_results` | `tool_use_id` | user content blocks of type `tool_result` |
| `marks` | record `uuid` | see the metric table |

A fact's session is the record's own `sessionId`, not the file's name. Inserts are upserts:
the stored row is replaced only when the incoming copy has a strictly earlier `ts`, or the same
`ts` and a smaller `session_id` (an arbitrary but order-independent tie-break). Ingesting files in
any order gives the same result, and re-reading a file changes nothing. A request's `ts` is its
earliest block record, which the same rule produces for free.

### 3. Metric definitions

"Main" means `agent_id IS NULL`; "sub" means a subagent transcript. Each is reported separately
and in total. Columns that may be missing in the source are stored as `NULL`, never `0`.

| metric | definition |
|---|---|
| `start_ts` / `end_ts` | min / max `ts` over the session's owned requests and marks |
| `active` | the newest owned fact is under 10 minutes old (shown only, not stored) |
| `project` | directory name under `projects/` of the file that is named after the session |
| `entrypoint` | `entrypoint` of the session's first request (`claude-desktop`, `cli`, `sdk-cli`) |
| `cc_versions` | distinct `version` over requests, in order of first use |
| `model` / `models` / `model_switches` | first main request's model; distinct models; number of adjacent changes in the main requests ordered by `ts` |
| `effort` / `efforts` / `effort_switches` | the same, over `requests.effort` |
| `prompts` | marks `prompt`: non-sidechain `user`, not a tool result, not `isMeta`, not `isCompactSummary`, not a slash command, `origin.kind` absent or `human` |
| `notifications` | marks `notification`: as above with `origin.kind = task-notification` |
| `commands` | marks `command`: the command name only (`/model`), never its arguments |
| `requests_main` / `requests_sub` / `subagents` | request counts; distinct `agent_id` |
| tokens | sums of `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens` (`cache_creation_input_tokens`), `thinking_tokens` (`usage.output_tokens_details.thinking_tokens`), each main and sub, and per model |
| `thinking_ms` | sum of `thinkingDurationMs` |
| `stop_reasons` | count per `stop_reason` over main requests |
| `tool_calls` / `tool_errors` | count of tool calls; of those whose result has `is_error = true`. Per-tool counts are a query, not a column |
| `compactions` | marks `compaction` (`trigger`, `preTokens`, `postTokens`, `durationMs`) |
| `api_errors` | marks `api_error` from `<synthetic>` assistant records (`apiErrorStatus`, `apiErrorType`) |
| `api_retries` | marks `api_retry` from `system/api_error` (`status`, `retryAttempt`, `maxRetries`) |
| `refusals` | requests with `stop_reason = refusal`, plus marks `refusal_fallback` |
| `turn_ms` | marks `turn_end` from `system/turn_duration` (`durationMs`, `messageCount`); present on only some turns, so reported as a median, not a sum |
| `cost_usd`, `lines_added`, `lines_removed` | the last `cost-state` record whose `sessionId` is the file's own, **as reported by Claude Code**: it includes background calls the transcript does not show (a `claude-haiku-4-5-20251001` entry appears in `modelUsage` but in no assistant record) and may reset on resume (2 of 100 successive pairs decreased) |
| `derived_from`, `derived_via` | first entry of a `derived-from` record (`via`: `launch`, `clear`, `compact`, `subprocess`, `fork`, `resume`) |

**Per-model breakdowns: yes.** They come free from request rows (`GROUP BY session_id, model`)
and are needed: 13 sessions switched model, and subagents can run a different model from
the main thread (`querySource` shows custom agents such as `agent:custom:reviewer`).

### 4. Flag join: watermarks over the existing event log, plus collector run intervals

The event log already supports exact reconstruction. Every event stores old and new values,
with absence and `null` kept apart (ADR 0002), so the flag state at time T is the current `state`
with every flag event after T undone, newest first (`old` absent → delete the key; otherwise set
it to `old`). That is a pure function, `state_at(current, events_after_T)`, costing about 2,095
dict operations plus the number of events.

We do not store per-session snapshots, because the join needs only an identity. The **flag
watermark** at T is the largest `events.id` with `source = 'flags'` and `ts <= T`, or `0` for the
baseline. Two moments with the same watermark saw the same flag state, and
`state_at` turns a watermark back into a full state whenever Phase 3 needs values. Watermarks are
computed in SQL views, never stored, so they cannot go stale:

- `requests.flags_wm` — at the request's own `ts`. This is the join Phase 3 should use.
- `session_metrics.flags_wm_start` — at `start_ts`, as Phase 2 asks.
- `session_metrics.flags_wm_settled` — at `start_ts + 60 s`. Claude Code fetches flags at startup,
  so a session can itself cause the push that changes "its" flags a few seconds in. When the two
  differ, the session's starting state is ambiguous.
- `session_metrics.flag_passes_during` — the number of distinct flag-pass timestamps in
  `(start_ts, end_ts]`.

**Coverage.** A watermark is only meaningful while the collector was watching. Add
`collector_runs(started_at, alive_at, startup_flag_events)`. `cgw watch` inserts a row at start,
records how many flag events its startup pass wrote, and updates `alive_at` every 60 s. Coverage at
T is:

| value | condition | flag state |
|---|---|---|
| `before_log` | T is before the first run's `started_at` | unknown |
| `observed` | within some run, allowing `alive_at` + 120 s | known |
| `gap_quiet` | between runs, and the next run's startup pass found no flag change | known, except changes made and reverted inside the gap |
| `gap_changed` | between runs, and the next startup pass did find changes | unknown: it could be either side |
| `down` | after the last `alive_at` + 120 s, with no later run | unknown |

The views set the watermark to `NULL` whenever coverage is not `observed` or `gap_quiet`.

**Sessions before the log** (everything before 2026-12-10 06:17:15 UTC, nearly the whole current
tree) are still ingested, with coverage `before_log` and no flag state. They give baseline
distributions and trends, and each request still carries its Claude Code version, which Phase 3's
binary flag-string diffs can use. We never back-fill the earliest known flag state into the past:
one push changed 132 keys, so that guess would be wrong most of the time.

The migration seeds one `collector_runs` row with `reconstructed = 1`. It starts at the earliest
flag `state.updated_at` (the baseline write, 06:17:15 UTC) and is alive at migration time, on the
evidence that the service has run since then (`NRestarts=0`, active since 01:17:54 EST).
Stage B checks that against the journal.

**Timestamp format.** One helper, `utc_iso(dt)`, renders aware UTC with
`timespec="microseconds"` and `+00:00`. Ingest converts every transcript `Z` timestamp through
it, and the collector switches its own `isoformat()` calls to it. Existing event rows already have
this form, except one whose microseconds happen to be exactly 0, and that sorts correctly anyway.

### 5. Ingestion: a separate `cgw ingest`, incremental by byte offset, run by a systemd timer

`cgw ingest` walks `projects/**/*.jsonl`. For each file it keeps a `transcript_files` row with
`dev`, `inode`, `size`, `mtime_ns` and `offset`, the byte just after the last newline it consumed:

- the file is unchanged (inode, size, mtime) → skip without opening it;
- the inode changed, or the size is now below `offset` → reset `offset` to 0 (safe, because
  ingest is idempotent);
- otherwise seek to `offset` and read only complete lines. A trailing partial line is left for
  the next run; that is how a session still being written is handled.

Facts from a chunk are parsed outside any transaction. They are then written, together with the
file's new `offset`, in one `BEGIN IMMEDIATE` transaction of at most 2,000 rows. A crash cannot
advance the offset past unwritten facts, and the write lock is held for milliseconds, so
`cgw watch` (busy_timeout 5 s) never waits noticeably. A line is JSON-parsed only if it contains
the quoted name of a wanted type; the prefilter may skip a line only when it cannot be a wanted
record. `fcntl.flock` on `<db>.ingest.lock` makes a second concurrent ingest exit at once
("already running"). A file that disappears gets `missing_since` set, and its facts are kept,
because the database outlives Claude Code's 30-day cleanup. `--full` resets every offset.

A `systemd` user timer runs it every 15 minutes, plus 5 minutes after boot (`Persistent=true`), as
a oneshot unit with `Nice=10`, `IOSchedulingClass=idle` and the same `ReadOnlyPaths` as `cgw.service`.

### 6. Schema version 2

`SCHEMA_VERSION = 2`. `_SCHEMA` becomes an ordered list of migrations, applied in one
transaction for every version above the one found. Version 2 only adds tables, indexes and views,
so a still-running version-1 `cgw watch` keeps working against a migrated database. Views are
dropped and recreated by any migration that changes them.

```sql
CREATE TABLE sessions (
    session_id TEXT PRIMARY KEY, project TEXT, entrypoint TEXT,
    derived_from TEXT, derived_via TEXT,
    cost_usd REAL, lines_added INTEGER, lines_removed INTEGER,
    api_duration_ms INTEGER, tool_duration_ms INTEGER          -- last own cost-state, as reported
) WITHOUT ROWID;
CREATE TABLE requests (
    message_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, agent_id TEXT, ts TEXT NOT NULL,
    model TEXT NOT NULL, requested_model TEXT, effort TEXT, per_turn_effort TEXT,
    cc_version TEXT, stop_reason TEXT,
    input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
    cache_write_tokens INTEGER, cache_write_1h_tokens INTEGER, thinking_tokens INTEGER,
    web_searches INTEGER, web_fetches INTEGER, thinking_ms INTEGER, request_ref TEXT
);
CREATE INDEX requests_session ON requests (session_id, ts);
CREATE INDEX requests_ts      ON requests (ts);
CREATE TABLE tool_calls (
    tool_use_id TEXT PRIMARY KEY, message_id TEXT NOT NULL, session_id TEXT NOT NULL,
    agent_id TEXT, ts TEXT NOT NULL, name TEXT NOT NULL
);
CREATE INDEX tool_calls_session ON tool_calls (session_id);
CREATE TABLE tool_results (tool_use_id TEXT PRIMARY KEY, ts TEXT NOT NULL, is_error INTEGER);
CREATE TABLE marks (
    uuid TEXT PRIMARY KEY, session_id TEXT NOT NULL, agent_id TEXT, ts TEXT NOT NULL,
    kind TEXT NOT NULL,                -- prompt|notification|command|compaction|api_error|
                                       -- api_retry|refusal_fallback|turn_end|injected
    data_json TEXT                     -- numbers and enum strings only, see Privacy
);
CREATE INDEX marks_session ON marks (session_id, kind);
CREATE TABLE transcript_files (
    path TEXT PRIMARY KEY, dev INTEGER, inode INTEGER, size INTEGER, mtime_ns INTEGER,
    offset INTEGER NOT NULL DEFAULT 0, ingested_at TEXT, missing_since TEXT
) WITHOUT ROWID;
CREATE TABLE collector_runs (
    id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, alive_at TEXT NOT NULL,
    startup_flag_events INTEGER, reconstructed INTEGER NOT NULL DEFAULT 0
);
-- views: flag_passes (ts, watermark, changes), requests_flagged (requests + flags_wm, coverage),
--        session_metrics (section 3 + section 4 columns), session_model_metrics
```

Stage C adds `request_configs(request_ref PRIMARY KEY, ts, model, max_tokens, effort,
thinking_type, thinking_display, betas_json, context_edit_types_json, config_hash)`, from
`api-request` records. Which betas and limits a request was sent with is the most direct trace a
flag can leave (requests carry 16–21 betas, and the set varies).

### 7. Privacy

Stored: identifiers (session, message, tool_use and record uuids, `agentId`, `requestRef`), the
project directory name, model names, effort values, Claude Code versions, entrypoints, token
counts, durations, stop reasons, tool **names**, slash-command **names**, HTTP status and error
**type** codes, compaction token counts, and request config (model, betas, limits, effort, thinking
mode).

Never stored, and never parsed beyond what the type checks need: message text, thinking, tool
inputs and outputs, `lastPrompt`, `customTitle`, `aiTitle`, `gitBranch`, `cwd`, PR links, account
and organization uuids, error message strings, file-history records, and `api-request-blob` (it
holds content). `data_json` in `marks` takes only an allow-list of numeric and enum fields per
kind. Test fixtures are synthetic; none is copied from a real transcript.

### 8. Report: `cgw sessions`

A new subcommand, read-only like `cgw report`, that never creates a database. One line per
session, newest last, grouped by local day:

```
2026-12-10 (Thursday)
  09:14  claude-growthbook-watcher  1h12m  opus-5-5/high  12 prompts  148 req (+31 sub)
         210 tools (3 err)  out 84k  think 41k  cache 96%  1 compact  0 err/2 retry
         flags #2731 (settled #2731, 0 passes during)
```

`--since`, `--project GLOB`, `--model GLOB` and `--limit` work as in `cgw report`. `-v` adds
per-model rows, the top 5 tools, `derived_from` and `cost_usd`. A header line shows when ingest
last ran and how many files it tracks, so stale data is visible. The flags column shows
`before log`, `gap?` or `down` instead of a watermark when coverage is not known.

## Stages

Each stage is verified on the real tree and the real database, as Phase 1's were.

**Stage A — extraction and ingest.** Pure `records.py` (one parsed record → facts), `times.py`
(`utc_iso`), schema v2 in `store.py` (tables and upserts, no views yet), `ingest.py` (walk,
offsets, chunks, lock), and `cgw ingest`.
*Verify on the real target:* run a full ingest against a copy of the live database and report
the time. The counts must match an independent survey script run on the same tree within the same
minute (about 19,500 requests, about 22,100 tool calls, 68 compactions, 52 API errors, 51 retries
on 2026-12-10, and growing). A second run with nothing written in between writes 0 rows and opens 0
files. During a live session, two runs a few minutes apart add exactly the new requests and advance
that file's offset. The 13 files with copied history add no request twice, and ties are counted
and reported. `stat`/`sha256sum` of a sample of transcripts are identical before and after.

**Stage B — flag join and the sessions report.** `collector_runs` with heartbeat and
`startup_flag_events` in `watch.py`, the seeded reconstructed run, pure `flagstate.py`
(`state_at`, `coverage`), the views, and `cgw sessions` (`sessions_report.py`).
*Verify:* `state_at(2026-12-10T06:17:16Z)` on the live database has 2,089 keys, the baseline count,
and replaying forward reproduces the current `state` exactly. A session that started between the
06:26 and 07:08 UTC pushes gets the first push's watermark, and every session from before 06:17
shows `before log`. After `systemctl --user restart cgw`, a second run row appears and the
heartbeat advances. The seeded run's interval agrees with `journalctl --user -u cgw`.

**Stage C — scheduling, request config and backup.** `install-unit` writes `cgw-ingest.service`
and `cgw-ingest.timer` under the same marker and `--force` rules, `request_configs` is added, and
`-v` shows the betas. `cgw backup <dir>` writes a consistent copy with SQLite's online backup API
(a plain `cp` of a live WAL database can be torn) to a timestamped file and keeps the newest few;
a daily `cgw-backup.timer` runs it. The destination defaults to a local directory and is meant to
be re-pointed off-machine once one is chosen.
*Verify:* `systemd-analyze verify --user` is clean. The timer fires under systemd with
`ReadOnlyPaths` in force (inspected as in Phase 1, without writing anything). A session finished
since the last run appears in `cgw sessions` without a manual ingest. Distinct `config_hash`
values over the real tree are counted, and their betas differ in the way the survey showed.
A backup taken while `cgw watch` and `cgw ingest` are running opens cleanly and passes
`PRAGMA integrity_check`, and rotation keeps exactly the configured number of copies.

## Files

New: `records.py`, `ingest.py`, `flagstate.py`, `sessions_report.py`, `times.py`, and tests
with synthetic JSONL fixtures. Changed: `store.py` (migrations, v2 schema, upserts, runs,
queries), `watch.py` (run row, heartbeat, `utc_iso`), `cli.py` (`ingest`, `sessions`), `unit.py`
(stage C), `AGENTS.md` and `docs/STATUS.md`. Unchanged: `transcripts.py`, `attribute.py`,
`extract.py` and `diff.py`.

## Alternatives considered

- **One row per session, with counters.** Simpler to report, but it cannot place work on either
  side of a mid-session flip, and it leaves Phase 3 with ~200 samples where it could have ~20,000.
  The session row is still there, as a view.
- **Counting only records whose `sessionId` matches the file.** It looked sufficient until the
  survey found 204 copied messages relabelled with the successor's own id.
- **Flag snapshots per session, or periodic snapshots.** 2,095 keys × every session is redundant
  when the diff log reconstructs any moment exactly. Periodic snapshots would only matter if replay
  were slow; at ~2,000 operations it is not.
- **A fingerprint of the full flag state per session.** It is equivalent to the watermark except
  that it also recognises a flip that was later reverted. It can be computed from
  `state_at(watermark)` in Phase 3 if that turns out to matter; storing it now would freeze a
  choice of hash.
- **Back-filling the earliest known flag state into the past.** A guess presented as data. One
  push changed 132 keys.
- **Ingesting inside `cgw watch`.** It would be near real time, but it needs recursive inotify over
  271 directories (counted 2026-12-10) that change on every message. The first scan would block flag passes for
  seconds, and the loop that took six review fixes would get more complex. Phase 3 is offline
  analysis, so 15 minutes of lag costs nothing.
- **Ingesting during `cgw sessions`.** It would break the read-only report, which is a
  non-negotiable of the reader design.
- **Using `promptId` as the turn count.** It disagreed with a direct count in 80 of 190 sessions,
  and we do not know what it groups.
- **Taking effort from settings and `/effort` commands.** It is recorded on each request, so
  that would be second-hand data.

## Consequences

- The flag-joined dataset starts on 2026-12-10, so for now Phase 3 has almost no "after" data for
  any flip. Historic sessions are metrics-only. That is the honest position.
- `cgw watch` gets a small change (a run row and a 60 s heartbeat write). That also fixes the
  STATUS note that a healthy service and a wedged one look the same: a stale `alive_at` is visible.
- Two processes now write the database. WAL, `BEGIN IMMEDIATE`, short ingest transactions and the
  5 s busy timeout already cover this, but Stage A must test a commit made while the other holds
  the lock.
- The database becomes the archive of transcripts Claude Code deletes after 30 days. Losing it
  loses that history, and it is not backed up.
- Behaviour depends on undocumented transcript fields that change between Claude Code versions
  (the survey saw 36 versions). Every field is optional in the parser, so a missing one becomes
  `NULL`. Ingest reports counts of records it skipped for missing keys, so silent drift shows up
  as a jump in that number.

## Risks

- **The "earliest copy wins" rule is inferred.** If a copy were ever stamped earlier than its
  source, the work would be credited to the wrong session. It affects 488 of 19,556 messages today.
  Stage A reports the ties and how many messages each session gained or lost to the rule.
- **The flags in effect may not be the flags on disk.** A long-running Claude Code process may hold
  flags in memory that are older than the cache file. The settled watermark and
  `flag_passes_during` expose the ambiguity; they do not resolve it.
- **Field meanings are unverified.** `perTurnEffort` vs `effort`, `cost-state` resets, and whether
  `usage` on the first block record is final. All three are stored as reported, with their source
  named.
- **Cold-cache first scan time is unmeasured.** It is mitigated by the idle I/O class and by
  making the first run a manual `cgw ingest`.

## Decisions on the open questions (2026-12-10)

1. **Task notifications stay a separate `notifications` count**, not turns. A turn measures what
   the user asked for; notifications depend on whether background tasks ran, which would
   confound comparisons across flag states. Both are stored as marks, so Phase 3 can still sum them.
2. **Request config is captured in Phase 2, stage C.** Transcripts are deleted after about 30
   days, so config not captured now is lost for good, and the beta set is the most direct trace a
   flag leaves.
3. **The 15-minute ingest timer stands.** Nothing needs fresher data, and the 30-day retention
   leaves ample slack.
4. **The database is backed up** (`cgw backup`, stage C). The destination is still open; it starts
   as a local directory.

## Amendment (2026-12-10): injected text is not a prompt

Stage A classed every non-`<command-` user text as a prompt. Measured against the real tree, the
records so classed began with: plain text 1130, `local-command-stdout` 77, `wake` 56,
`pasted_content` 33, `system-reminder` 10, `bash-input` 8, `ci-monitor-event` 2,
`launch-selected-element` 1, and image-only content 3. The tagged ones are text Claude Code
injects, not something the user asked for, so they inflated `prompts`.

Rule: a user record whose first non-space text (the string content, or the first text block of a
list) opens one of `local-command-stdout`, `local-command-caveat`, `local-command-stderr`,
`system-reminder`, `wake`, `bash-input`, `bash-stdout`, `bash-stderr`, `ci-monitor-event` is not a
prompt. It becomes a mark of kind `injected` with `data_json` `{"tag": "<name>"}`, the name taken
from that fixed list and never from the record. Everything else stays a prompt, including
`pasted_content` (the user pasted it), `launch-selected-element`, unknown tags and image-only
content. The `prompts` metric is therefore the `prompt` marks only; `injected` marks are kept so the
exclusion stays visible and countable.

Also added in stage A review: `sessions.api_duration_ms` and `tool_duration_ms` from `cost-state`
`totalAPIDuration` / `totalToolDuration` (milliseconds assumed, unverified), and
`sessions.entrypoint` (first value seen wins). `cgw ingest` reports `ties` (same key and ts, another
session id) and `moved` (a stored row's session id changed because another copy won); a tie on ts
is settled by the smaller session id, and for `tool_results`, which carry no session id, by outcome
(error over success over unknown).

### Known limitation: which session a tied copy belongs to (2026-12-10)

Measured on the real tree after stage A: 203 request ids exist in two or more sessions with the
*same* earliest timestamp (588 tied rows across all tables, about 1%). The stage A rule, smaller
`session_id` wins, is order-independent but arbitrary: it picks the session that started first in
only 86 of the 203 cases, so the rest are credited to a successor session that copied them.
Per-request analysis is unaffected (a copy has the original's timestamp, so the same flag
watermark); per-session totals are off by about 1%. Planned for stage B: keep the tied
alternatives in a small side table and resolve them after each ingest in favour of the session
whose earliest record is earliest, which stays order-independent because it runs once all copies
are in.

*Resolved in stage B:* tied alternatives are kept in `tie_alternatives` and resolved after every
ingest. On the real tree all 203 tied request ids now belong to the earliest-started session.
