# 0006. Per-client flag state: name each pass's writer, join each request to its own client

Date: 2026-12-10 · Status: accepted · Builds on [0003](0003-session-metrics.md), [0004](0004-client-switch-attribution.md) · Issue #19

All times are UTC.

## Context

`requests_flagged` and `cgw sessions` give each request the state of the shared cache in
`~/.claude.json` at that moment. Every Claude Code client writes its own flag set into that cache
(ADR 0004), so a CLI request is tagged with Desktop's set whenever Desktop wrote last. The stored
labels do not fix this. ADR 0004's `client_switch` only exists since the 23:21 deploy, it cannot
name the writer, and the part of a switch pass that the reversal check does not cover stays
`server`. Two examples are 21:52:11 and 04:26:13: both carry the same 8 to 12 changes in the same
direction (`tengu_breezy_wolf` `"off"` → `"end"`, `tengu_eager_kazoo`, `tengu_keen_otter`, ...).

We replayed the live event log to rebuild the cache state after every pass. The prototype used
read-only queries, with throwaway scripts that are not committed. It covered 4,830 flag events in
50 passes plus the baseline (51 states), from 06:17:15 to 04:26:13.

1. **Each write replaces the whole set.** Every one of the 51 states matches one client on all
   12 signature keys below and the other client on none. If writes merged, some states would mix.
   The two sets differ on 56 keys, each of which changes in all 39 large switch passes, for example
   `experiment.tengu_cowork_chrome_automode_default` (Desktop only),
   `flags.tengu_toasty_breeze.*` (CLI only) and `tengu_velvet_hammer_*` (true for the CLI, false
   for Desktop).
2. **Version is part of a client's identity, not just its kind.** Three cases:
   - Desktop ran Claude Code 2.1.335 until about 21:21 and 2.1.341 afterwards, and its set moved
     by 144 keys across that update.
   - At 21:52:11 and 04:26:13 a newly launched CLI 2.1.345 wrote a set that differs by 8 keys
     from the set of the CLI 2.1.341 session that had been running since 19:47. The 2.1.341
     session's hourly refetches kept writing its own set (19:45, 20:41, 21:43, 22:44, 23:39, ...).
   - The transcripts confirm it: requests from the long-running session carry `cc_version`
     2.1.341, and the two sessions that started 48 s and 55 s after those passes carry 2.1.345.
   So the writer is a *profile*, made of client kind and version. A change between versions is
   not a server push.
3. **Similarity does not survive a version change.** Two other classifiers failed on the same
   data:
   - Nearest previous state over all keys put 9 of the 10 Desktop passes after 21:21 down as CLI
     and left 1 ambiguous.
   - Majority vote over the keys where the two last states differ put all 10 down as CLI.
   Desktop's 144-key update made its new set closer to the CLI's than to its own old set. The keys
   that are gated on the client kind did not move.
4. **No write-time signal names the writer.** Inside the service sandbox `/proc/<pid>/exe` is
   EACCES (ADR 0004). `io`, `environ` and `fd` need the same ptrace-level access (unverified in
   the sandbox). Nothing records which process wrote a file. `/proc/<pid>/stat`, which gives the
   start time, and `cmdline` are readable. They reveal launches, and transcripts show launches too.
   One undocumented key, `clientDataCacheSlots`, holds an `entrypoint` and a ms timestamp `at` per
   slot. Of its 4 slots, 2 match a logged fetch, 267 ms and 269 ms after it, and both agree with
   the signature: `claude-desktop` at 21:21:53 and `cli` at 21:52:11. The other 2 match no pass.
   It is refreshed on some launches, not on hourly refetches.
5. **Clients fetch hourly per process.** Consecutive passes of the CLI 2.1.341 profile were
   55 to 62 minutes apart. Passes from different clients landed as close as 1.7 s apart (17:17:02
   Desktop, 17:17:04 CLI).

## Decision

### 1. A pass's writer is a profile: kind from a signature, version from evidence

A **flag pass** is the set of `flags` events sharing one `ts` that change at least one `flags.*`
or `experiment.*` key. A pass that only touches `unpin.*` or `meta.*` was written by a client, not
fetched. It gets status `not_a_fetch` and no writer. The **baseline**, the earliest flags
`state.updated_at` with watermark 0, is classified like a pass.

**Kind: a fixed signature table.** A pass is classified by its *post-state*: the whole cache after
the pass, so a burst that merged several writes is still judged by its last writer's full set. A
module constant lists keys whose value depends on the client kind. Each entry is
`(key, cli expects, desktop expects)`, and an expectation is `PRESENT`, `ABSENT` or a JSON value
compared with `values_equal`:

| key | cli | desktop |
|---|---|---|
| `experiment.tengu_cowork_chrome_automode_default.experimentId` | absent | present |
| `experiment.tengu_vast_fog.experimentId` | present | absent |
| `flags.tengu_toasty_breeze.enabled` | `true` | `false` |
| `flags.tengu_nifty_lemur.enabled` | `true` | `false` |
| `flags.tengu_amber_moleskin.200000.sdk` | present | absent |
| `flags.tengu_auto_mode_config.modelByMainModel.claude-opus-5-5` | present | absent |
| `flags.tengu_mossy_lake` | `"on"` | `"off"` |
| `flags.tengu_swirling_spark` | `"on"` | `"off"` |
| `flags.tengu_sunny_locket.mode` | `"compact"` | `"compact_on_return"` |
| `flags.tengu_wobbly_petal.sdkHosts` | `false` | `true` |
| `flags.bot_protected_tengu_velvet_harbor` | `true` | `false` |
| `flags.tengu_quiet_dolphin` | `true` | `false` |

Each row is a different flag, so one rollout cannot move several votes. `tengu_velvet_hammer_*` is
left out on purpose: it is the flag readers asked about, and a classifier built on it could not
then report its changes. A kind wins with at least ⌈2n/3⌉ votes (8 of 12) and at most ⌊n/6⌋
(2) for the other kind. Anything else is `ambiguous_kind`, so a decaying signature fails loudly
instead of drifting. New kinds, such as a VS Code signature, are added to the table when one is
observed, as ADR 0005 does with prompts.

**Version: first rule that gives exactly one answer.** The inputs are:
- the pass's running clients, parsed from its stored `clients:` detail;
- session starts: the first record of each session, its kind and its first request's
  `cc_version`;
- request activity: `(kind, ts, cc_version)`.

Kinds come from `sessions.entrypoint` (`cli` → `cli`, `claude-desktop` → `desktop`). The rules,
in order:

1. `launch`: sessions of this kind whose first record is in `(T, T + 5 min]`. If they all have
   one version, use it. Claude Code fetches at startup, before the first prompt is written.
2. `running`: the pass's `clients:` list names exactly one version of this kind, and it is
   known. An unknown (`?`) process of the kind could be the writer, so it blocks the rule. In
   practice this is Desktop only, because the sandbox records the CLI as `cli ?`.
3. Candidates:
   - When the kind has an earlier pass: its last resolved version, plus the versions of its
     requests in `(last assigned pass of this kind, T + 5 min]`, plus the versions of its
     profiles seen in the last 24 h.
   - For the kind's first pass: the version of its latest request in `[T − 24 h, T]`.

   Then:
   - one candidate → `only`;
   - otherwise → `nearest`: the stateful candidate whose last state is closest to the post-state,
     counting differing `flags.*` and `experiment.*` keys, if it is under half the next distance;
   - a candidate with no state yet allows `nearest` only at distance 0;
   - else `ambiguous_version`.

**Per-profile changes.** For an assigned pass, its profile's previous pass is `prev_ts`. The pass's
changes are the diff between those two post-states over `flags.*` and `experiment.*`, using the
diff rules of ADR 0002. That is not the diff of the stored events, which compares adjacent cache
states. The first pass of a profile is `profile_start`, with no changes. Pass status:
`assigned`, `ambiguous_kind`, `ambiguous_version` or `not_a_fetch`.

### 2. A `server` change is one that differs from the same profile's previous state

Each per-profile change is a row of `client_flag_changes` with status:

- `flap` when the same profile's next change to that key, within **10 minutes**, restores the old
  value. Both changes of the pair get `flap`. Pairs are disjoint: a toggle 0 → 1 → 0 → 1 within
  the window gives `flap`, `flap`, `server`, keeping the net change. The only case in the log is `tengu_quiet_badger`,
  true → false → true at 21:22:48 and 21:22:53 on Desktop 2.1.341, while Desktop was restarting.
  The server does not roll back within seconds: the rollbacks it did make (`tengu_dapper_glen`,
  `tengu_stateful_gosling`, `tengu_foamy_pond`) took 2 to 5 hours and showed up in both clients.
  A 6-hour window would have labelled those 5 genuine rollbacks `flap`.
- `server` otherwise.

The change happened at the server at some point in `(prev_ts, ts]`, and that profile first applied
it at `ts`. The same key and value showing up in the other client within hours is corroboration,
not a requirement. It held for 57 of 171 CLI changes, within 3 h.

### 3. Requests join their own profile's state

`requests_flagged` gains the columns below. The existing `flags_wm` and `coverage` stay as the
cache-level view.

| column | meaning |
|---|---|
| `client_kind` | `cli` / `desktop` from `sessions.entrypoint`, else NULL |
| `client_wm` | watermark of the latest `assigned` pass of `(client_kind, r.cc_version)` at or before `r.ts`, when `client_coverage` is `observed` or `gap_quiet`, else NULL |
| `client_state_ts` | `state_ts` of that pass: the ts of the profile's latest pass that changed something, or its `profile_start`. Two requests with the same value saw the same flags |
| `client_coverage` | the first of these that holds, in this order: |

1. `unmapped`: `client_kind` or `cc_version` is NULL (`sdk-cli` until the amendment of
   2026-12-17, empty, VS Code, older records).
2. The cache-level `coverage` when it is not `observed` or `gap_quiet` (`before_log`,
   `gap_changed`, `down`).
3. `pending`: `flag_writers` is empty, or a flag pass at or before `r.ts` has a higher watermark
   (`MAX(events.id)`) than every `flag_writers` row (by id, not ts, since a clock step back gives a
   pass an older ts and a higher id). That pass has not been assigned yet; the next `cgw ingest`
   will assign it.
4. `no_state`: the profile has no assigned pass yet. The request never borrows another client's
   set, nor another version's.
5. `ambiguous`: between the profile's pass and `r.ts` there is an `ambiguous_kind` pass, or an
   `ambiguous_version` pass of the same kind. That pass might have been this profile's.
6. `gap_changed`: a collector run started in `(pass ts, r.ts]` whose startup pass found changes.
   A NULL count counts as changes, as in `coverage`.
7. Otherwise the cache-level value, `observed` or `gap_quiet`.

`state_at` stays as it is. A profile's state is the cache state after one of its passes, so
`state_at(current, events with id > client_wm)` rebuilds it exactly. `session_metrics` gains the
same columns at `start_ts` and `settled_ts`. They use the session's kind and its first request's
`cc_version`, and add `client_changes_during`: the number of distinct `server` change timestamps
for that profile in `(start_ts, end_ts]`. It is NULL, not 0, when the session's start coverage is
`unmapped` or `pending`: the count cannot be known.

### 4. Derived at query time, never by rewriting events

Stored events keep the labels they were written with. They describe the cache, and ADR 0004's
`client_switch` stays correct as a cache-level statement. The per-client view goes into two
**derived tables** that `cgw ingest` rebuilds from scratch after `resolve_ties`, from `events`,
the flags `state`, `requests` and `sessions`. The rebuild deletes and inserts in one transaction.
Dropping either table loses nothing. `refine.py` stays the only code that updates an event, so
this ADR needs no exception to that rule. Events from before v0.2.0 need no migration: the
classifier reads post-states, not stored labels, so all 38 pre-deploy passes are treated exactly
like the later ones.

Why tables and not views: reconstructing states and diffing non-adjacent ones is not expressible
in SQL at any reasonable cost. The `launch` rule also looks 5 minutes ahead into transcripts that
arrive with ingest. Rebuilding in full on every ingest re-decides recent passes as late evidence
arrives, and picks up rule changes without a migration. The prototype took 0.43 s, interpreter
start included, for the whole log.

### 5. Schema version 5

```sql
CREATE TABLE flag_writers (
    ts TEXT PRIMARY KEY,           -- the pass's events.ts; the baseline's flags state.updated_at
    watermark INTEGER NOT NULL,    -- MAX(events.id) of the pass; 0 for the baseline
    status TEXT NOT NULL,          -- assigned | ambiguous_kind | ambiguous_version | not_a_fetch
    kind TEXT,                     -- cli | desktop; NULL unless status is assigned/ambiguous_version
    version TEXT,                  -- NULL unless assigned
    how TEXT,                      -- launch | running | only | nearest; NULL unless assigned
    votes TEXT,                    -- 'cli=12 desktop=0'
    prev_ts TEXT,                  -- the profile's previous pass; NULL at profile_start
    state_ts TEXT,                 -- the pass that introduced this profile state
    changes INTEGER                -- per-profile changes vs prev_ts; NULL at profile_start
) WITHOUT ROWID;
CREATE INDEX flag_writers_profile ON flag_writers (kind, version, ts);
CREATE TABLE client_flag_changes (
    ts TEXT NOT NULL, kind TEXT NOT NULL, version TEXT NOT NULL, prev_ts TEXT NOT NULL,
    key TEXT NOT NULL, old_json TEXT, new_json TEXT,  -- SQL NULL = absent, as in events
    status TEXT NOT NULL,                               -- server | flap
    PRIMARY KEY (ts, key)
) WITHOUT ROWID;
-- views requests_flagged and session_metrics are dropped and recreated with the client columns
```

Transcript offsets are **not** reset, because no new transcript fact is needed. The upgrade order
matters: an older build refuses a v5 database, so upgrade the installed tool and restart `cgw`
before any v5 build opens the live database. Until the first ingest after the upgrade, every
request after the log start reads `pending`.

### 6. What Phase 3 (`cgw impact`, #2) gets

- Change points: `client_flag_changes WHERE status = 'server'`, grouped by `(kind, version, ts)`.
  Each group is one fetch's co-changing keys, with `prev_ts` as the earliest possible change time.
- Samples: `requests_flagged` rows with `client_kind = 'cli'`, `client_coverage IN ('observed',
  'gap_quiet')`, and the profile's `cc_version`. Before means `client_state_ts = prev_ts`'s
  `state_ts`; after means `client_state_ts = ts`.
- Values, when needed: `flagstate.state_at(current, events after client_wm)`.

## Alternatives considered

- **Extend ADR 0004's reversal check per pass at write time.** It needs an alternation before it
  can say anything, it leaves the first pass of each series `server`, and it never names a writer.
  It also gives nothing when only one client runs.
- **Nearest previous state, or a vote over all differing keys.** These need no table, but on the
  real log they put 9 and 10 of the 10 Desktop passes after its 2.1.335 → 2.1.341 update down as
  CLI (Context, point 3).
- **Profiles by kind only.** Simpler, but then:
  - the CLI 2.1.345 launches become 8- and 12-key `server` changes, and the 2.1.341 refetch at
    22:44 a reverse one;
  - Desktop's update becomes a 144-key "server change", the largest of the day;
  - CLI 2.1.341 requests are joined to 2.1.345's set.
- **Name the writer at write time.** No unprivileged signal ties a write to a process (Context,
  point 4), and the non-negotiable rules out auditd as a requirement. `clientDataCacheSlots`
  agrees with the signature in both cases it covers, but it is undocumented and only covers some
  launches. It is a candidate for a later corroboration line in the detail, not a decision input
  (#27).
- **A migration that relabels stored events.** A per-profile change is a diff between non-adjacent
  states, so relabelling rows cannot express it. At 04:26:13 the 80 cache events hold 12 `server`
  labels, while the profile's real change is 17 keys accumulated since 21:52:11. It would also
  freeze today's rules into the log and add a second kind of event update.
- **Compute in Python at report time, with no table.** The SQL views could not join to it, and
  every reader would replay the whole log.
- **A learned signature** (keys that differ in every observed pair). It still needs a fixed anchor
  to name the sides, and it adds a training step whose failures are quiet. Revisit if the fixed
  table needs frequent edits.

## Consequences

- A CLI request is joined to the CLI's own set even when Desktop wrote last, which covers 265 of
  the 1,319 CLI requests since the log began. The 10 CLI requests made before the CLI's first
  pass are `no_state` instead of carrying Desktop's set.
- A `server` change now means one profile's set changed between two of its own fetches. Over the
  log, that is 228 `server` and 2 `flap` key changes in 38 passes, against 4,013 events stored as
  `server`. `tengu_velvet_hammer_*` has no per-profile change at all.
- `cgw report` still shows the stored labels. `-v` adds the writer, so reports and the database
  stay readable by older builds' rules. A per-client timeline report is left to Phase 3.
- The signature is tied to today's flag names. When rollouts erode it, passes turn
  `ambiguous_kind`, `cgw ingest` prints the count, and the table needs an edit. One edit
  reclassifies all history at the next rebuild.
- Clients without a mapping (`sdk-cli`: 7 sessions, empty: 2, VS Code: none seen) are `unmapped`.
  A VS Code set that happened to satisfy the CLI signature would be counted as the CLI's.
  `sdk-cli` stays unmapped on purpose: its flag set has not been observed, so joining it to the
  CLI's would be a guess. (Superseded: see the amendment of 2026-12-17.)
- Two accounts were in use on 2026-12-10. Neither profiles nor requests carry the account, so an
  account switch within one kind and version reads as a `server` change. ADR 0004 deferred an
  account fingerprint, and this leaves it deferred (#26). Phase 3 must treat this as a known
  source of false change points.
- Flags in effect can lag the cache by up to one refetch interval per process. One profile can
  run several processes, and each applies a new set at its own next fetch. The ADR 0003 risk
  stands.
- `AGENTS.md` needs one architecture line pointing here, with an equal trim, since it is at its
  limit.

## Validation on the live log (to 2026-12-11T04:26:13)

| | count |
|---|---|
| states classified (50 passes + baseline) | 51 |
| kind `cli` / `desktop` / `ambiguous_kind` | 28 / 23 / **0**; every vote 12–0 |
| profile cli 2.1.341 / cli 2.1.345 / desktop 2.1.335 / desktop 2.1.341 | 26 / 2 / 13 / 10 |
| version unresolved | **0** |
| version rule `only` / `launch` / `nearest` / `running` | 31 / 7 / 7 / 6 |
| `profile_start` / no change / with changes | 4 / 9 / 38 |
| per-profile key changes `server` / `flap` | 228 / 2 |

The passes the issue singled out came out as follows:

- 21:52:11 is cli 2.1.345 `profile_start`, found by `launch`.
- 22:44:36 is cli 2.1.341 by `nearest`, at distance 5 against 13, with 5 changes.
- 04:26:13 is cli 2.1.345 by `launch`, with 17 changes since 21:52:11. 14 of the 17 had already
  reached 2.1.341 in between, and none is in the `breezy_wolf` group.
- 21:21:53 is desktop 2.1.341 `profile_start`, found by `launch`.
- The genuine changes the brief names are all per-profile changes: 17:17:02 (6, with
  `tengu_typed_pebble` 0 → 60000), 15:09:33 (8), 14:10:17 (4), 20:41:16 (5) and 01:15:20 (6),
  plus the single-key passes.

## Implementation plan

Tests come first in each stage. Fixtures are synthetic: tests pass their own `signature=`, with
invented key names.

**Stage 1: the pure assignment.** New module `writers.py`, which imports `diff` and not `store`.
It holds the public types:

```python
PRESENT: Final; ABSENT: Final                    # signature expectations
@dataclass(frozen=True) class SignatureKey: key: str; cli: Any; desktop: Any
SIGNATURE: tuple[SignatureKey, ...]              # the table in Decision 1
ENTRYPOINT_KINDS: Mapping[str, str] = {"cli": "cli", "claude-desktop": "desktop"}
LAUNCH_WINDOW = timedelta(minutes=5); FLAP_WINDOW = timedelta(minutes=10)
RECENT_PROFILE = timedelta(hours=24); NEAREST_MARGIN = 2
@dataclass(frozen=True) class KindVote: kind: str | None; votes: Mapping[str, int]
@dataclass(frozen=True) class FlagPass: ts: str; watermark: int; changes: Sequence[Change]; clients: tuple[Client, ...] | None
@dataclass(frozen=True) class SessionStart: kind: str; first_ts: datetime; version: str
@dataclass(frozen=True) class Activity: kind: str; ts: datetime; version: str
@dataclass(frozen=True) class ProfileChange: key: str; old: Any; new: Any; status: str  # server|flap
@dataclass(frozen=True) class Writer: ts: str; watermark: int; status: str; kind: str | None; version: str | None; how: str | None; votes: str; prev_ts: str | None; state_ts: str | None; changes: tuple[ProfileChange, ...] | None
```

and these functions:

```python
def tracked(state: Mapping[str, Any]) -> dict[str, Any]              # flags.* and experiment.* only
def vote_kind(state, signature=SIGNATURE) -> KindVote
def resolve_version(kind, ts: datetime, post: Mapping, *, clients, launches: Sequence[SessionStart],
                    activity: Sequence[Activity], last_version: str | None, last_pass: datetime | None,
                    profiles: Mapping[tuple[str, str], tuple[datetime, Mapping]]) -> tuple[str | None, str]
def assign_writers(baseline_ts: str, baseline: Mapping[str, Any], passes: Sequence[FlagPass], *,
                   sessions: Sequence[SessionStart], activity: Sequence[Activity],
                   signature=SIGNATURE) -> list[Writer]                # replays forward; marks flaps
```

`clients.py` gains `parse_clients(detail: str | None) -> tuple[Client, ...] | None`, the inverse
of `describe_clients`. It returns `None` for no segment, `unknown`, or `none running`, and maps
`?` to a `None` version.

Tests:
- Votes:
  - 12–0 for either kind gives that kind;
  - 10–2 still gives it;
  - 9–3 is ambiguous;
  - all signature keys missing is ambiguous;
  - `0` is not a match for `false`.
- An `unpin.*`-only pass is `not_a_fetch`.
- **Two interleaved clients** (#19):
  - a Desktop baseline, then D, C, D, C every 30 min, with a server change on one key reaching
    C first and D a pass later;
  - expect exactly one `server` change per profile on that key, and none from the alternation;
  - expect every C pass's `prev_ts` to be the previous C pass.
- Two fetches 2 s apart (D, then C) are assigned D and C.
- A merged burst whose events go straight from D's set to C's is assigned C, and D's profile is
  unaffected.
- Only one client running: every pass is `cli`, and nothing is ambiguous.
- Version rules:
  - `launch` at +50 s;
  - `running` from `clients: cli ?, desktop 2.1.341`;
  - `only`;
  - `nearest` at distances 1 against 13;
  - distances 5 against 8 give `ambiguous_version`;
  - a stateless candidate only at distance 0;
  - a kind's first pass uses its latest request within 24 h.
- A profile's diff is taken across another client's pass, not against the cache.
- `profile_start` has no changes.
- Flaps:
  - an undo within 10 min marks both changes `flap`;
  - an undo after 2 h marks both `server`.
- Absent versus `null` is a change.
- `parse_clients` round-trips `describe_clients`.

**Stage 2: schema v5 and the rebuild.**
- `store.py`: `_V5` (Decision 5) and `SCHEMA_VERSION = 5`.
- New `Store` methods:
  - `Store.writer_inputs() -> WriterInputs`: the baseline ts, the flags state, the flag events
    with each pass's parsed clients, `SessionStart`s, and `Activity` since the baseline − 24 h,
    all mapped through `ENTRYPOINT_KINDS`;
  - `Store.replace_writers(writers: Sequence[Writer]) -> WriterStats`: delete and insert both
    tables in one `write()` transaction;
  - `Store.rebuild_writers() -> WriterStats`.
- `ingest._ingest` calls `rebuild_writers()` after `resolve_ties()`. `IngestStats.writers`
  holds the stats, and `cgw ingest` prints
  `writers: N passes (cli A, desktop B), K ambiguous kind, U unresolved version, F flaps`.

Tests:
- the v4 → v5 migration creates the tables and leaves `transcript_files` offsets untouched;
- a v4 build refuses v5 (existing pattern);
- rebuilding twice gives identical rows;
- a rebuild never changes `events` (row count, ids, attribution and detail, compared before and
  after);
- a rebuild after new events includes them.

**Stage 3: views and per-client coverage.**
- `flagstate.client_coverage(ts, kind, version, writers, runs, passes) -> tuple[str, int | None, str | None]`
  applies Decision 3's order and returns `(client_coverage, client_wm, client_state_ts)`.
- `views.py`:
  - a `_client(t, kind_sql, version_sql)` helper;
  - `requests_flagged` gains `client_kind`, `client_wm`, `client_state_ts` and `client_coverage`;
  - `session_metrics` gains `client_kind`, `client_version`, `client_wm_start`,
    `client_state_start`, `client_coverage_start`, `client_wm_settled`,
    `client_coverage_settled` and `client_changes_during`.

Tests:
- One case table drives both the SQL and the Python, as `test_flag_views.py` does. The cases:
  - `unmapped` for `sdk-cli`, empty, NULL and a NULL `cc_version`;
  - `before_log` and `down`, passed through;
  - `pending` with an empty table, and with a newer pass;
  - `no_state`, for a CLI request while the cache holds Desktop's set;
  - `ambiguous`, from an `ambiguous_kind` pass in between;
  - `gap_changed`, from a later run with `startup_flag_events = 3`; with 0 it is unaffected;
  - `observed`, with the right watermark.
- The interleaved fixture end to end through the store: no CLI request's `client_wm` belongs to
  a pass whose writer kind is `desktop`.
- A session that spans two versions uses its first request's version.

**Stage 4: reports.**
- `sessions_report._flags` shows the client watermark: `flags cli #W (settled #W2, N changes
  during)`. Uncovered cases show `client?`, `pending ingest`, `no client state` or `writer?`.
  `-v` adds the old cache-level line as `cache flags #W ...`.
- `report.render(..., writers: Mapping[str, Row] | None)` annotates the first event of each flag
  pass under `-v`: `writer: cli 2.1.341 (nearest); 1 change for this client`, or
  `writer: ambiguous (cli=5 desktop=4)`.

Tests: the rendered strings for each status.

**Stage 5: verify on the real target.**
- Take a copy of the live database (`cgw backup` into a scratch directory, then gunzip) and run
  `CGW_DB=<copy> uv run cgw ingest`.
- Up to 2026-12-11T04:26:13, the following must reproduce this ADR's validation table: `SELECT
  status, kind, version, how, COUNT(*) FROM flag_writers GROUP BY 1,2,3,4`, and the `server` /
  `flap` counts.
- `SELECT COUNT(*) FROM requests_flagged r JOIN flag_writers w ON w.watermark = r.client_wm WHERE
  w.kind <> r.client_kind` must be 0.
- `client_flag_changes` must have no `%velvet_hammer%` rows for that period.
- `events` must be identical before and after: count, `MAX(id)`, and a hash of
  `id||attribution||COALESCE(detail,'')`.
- Then deploy:
  1. merge;
  2. `uv tool install --force ...@main`;
  3. `systemctl --user restart cgw`, which migrates the database;
  4. `systemctl --user start cgw-ingest`;
  5. check `cgw sessions` for a CLI session that overlaps a Desktop pass.
- Issue #19's done criterion: after a full day with both clients open, 0 `ambiguous_kind` passes.
  A freshly launched `claude` must show as a `launch`-assigned pass with its version. Desktop
  must show as `running`. With Desktop quit for an hour, there must be only CLI passes and none
  ambiguous.
- Update `docs/STATUS.md`, `docs/HANDOFF.md` and one line in `AGENTS.md`, with a trim.

## Amendment (2026-12-17): headless runs are a third kind

Issue #47. `claude -p` (entrypoint `sdk-cli`) had not been observed writing the cache when this was
accepted. It gets its own flag set, and that set takes 9 of the 12 Desktop votes and 2 of the CLI's, so
Decision 1 called it Desktop. On the live log that produced 496 of the 807 `server` changes credited
to Desktop.

- **Kind `headless`.** `sdk-cli` maps to it. Its signature is a table of its own, 11 flags, read
  before the two-way vote. Nine were found because their headless value occurs in no CLI or Desktop pass
  (270 passes); the other two separate it from Desktop only. They come from 4 headless passes and held
  in 3 more, across versions 2.1.346 to 2.1.351. Two more such flags, a message text and a server
  list, are left out because their content can change.
- **Thresholds.** 9 of 11 makes a pass headless, unless the set also reads as the CLI's, which is
  `ambiguous_kind`. With 4 to 8, a set that reads as the CLI's stays the CLI's (a real headless set
  gets 2 of its 12 votes), and any other is `ambiguous_kind`: a decaying table must fail loudly, not
  turn headless runs back into Desktop.
- **A separate table, not a third column.** In the shared table the headless votes would count against
  the other two kinds and break their margin rule.
- **Version.** The `launch` rule differs. An interactive session's first record is the user's first
  prompt, some time after its pass. A headless run has its prompt at once: in the 7 observed passes
  its first record falls between 0.5 s before and 3.1 s after the pass. So the writer is the headless
  session that started nearest the pass, within 10 s either side. `running` never applies: a headless
  process has the same binary path as the interactive CLI. The other rules are unchanged.
  Known limit: when headless runs of two versions start within seconds of each other, or one starts
  as another refetches, nearest can name the wrong one, and the next pass then shows false `server`
  changes. The closest two versions in the log are 22 s apart.
- **Schema v7** recreates the views, which hold the entrypoint mapping. History is corrected by the
  next ingest.
- Not covered: other SDK entrypoints have not been observed and stay `unmapped`. `cgw impact --kind`
  still offers only `cli` and `desktop`.
