# 0002. Flattening, tracked keys, and how absence is stored

Date: 2026-12-09 · Status: accepted · Builds on [0001](0001-stack.md)

## Context

Before writing the collector core we read the live sources. Four things did not match what
ADR 0001 and `AGENTS.md` assumed.

1. `~/.claude.json` holds **two** flag caches, `cachedGrowthBookFeatures` and `cachedFeatureFlags`.
   On 2026-12-09 they were equal (same 1,750 keys, `==` true), and `cachedFeatureFlagsAt` equalled
   `cachedGrowthBookFeaturesAt`.
2. `cachedGrowthBookFeaturesAt` is `1796876718321` — epoch **milliseconds**, not seconds.
3. Flag values are not scalars. Of the 1,750: 1,427 bool, 92 int, 85 str, 4 float, 18 `null`,
   **100 objects** and **24 arrays**. `tengu_agile_glade` alone is a 60-key object of sample rates;
   `tengu_velvet_ibis` is `{}`.
4. All 24 array-valued flags are membership lists — model lists (`tengu_iridescent_coral`),
   server denylists (`tengu_mcp_negotiation_server_denylist`), tier lists, and one array of
   objects (`tengu_harbor_ledger`). None is an ordered sequence.

The user's `settings.json` has no top-level `effortLevel` at all; effort lives in
`modelSettings.<model>.effortLevel`. It also has `switchModelsOnFlag: false`, which governs
whether a server flag may change the running model — the single most relevant key in the file,
and one `AGENTS.md` did not list.

## Decision

**Flattening.** Only non-empty objects recurse. `{}` and `[]` are values. `false` and `null` are
values, not absences. A non-empty array is **one leaf**, not one leaf per index.

**Array comparison.** Arrays are compared as multisets, but stored in the order actually seen. A
reorder is not a change; adding, removing or duplicating a member is.

**Type-strict comparison.** Values of different types differ, so `0` → `false` and `1` → `true`
are changes. Python would otherwise call them equal. Floats are compared on their JSON form, so a
`NaN` value (which `json.loads` accepts) equals itself instead of emitting a change on every read.

**Escaped separators.** A literal `.` in a key name becomes `\.` (and `\` becomes `\\`), so a flag
named `a.b` cannot collide with the nested path `a` → `b`. No live key contains a dot today.

**A malformed source aborts.** If a tracked container is present but is not an object, extraction
raises `MalformedSource` rather than treating it as `{}`. An empty flag cache would otherwise diff
to ~2,095 "removed" events and overwrite the stored state — and `~/.claude.json` is rewritten
concurrently, so a partial read is a question of when, not if.

**The mirror.** Track `cachedGrowthBookFeatures` only, plus one synthetic boolean key
`meta.mirror_diverged` (`cachedFeatureFlags != cachedGrowthBookFeatures`).

**Fetch time** is event metadata (`events.fetched_at`), not a tracked key, and is read as
milliseconds.

**Tracked settings keys.** `model`, `effortLevel`, `autoCompactWindow`, `switchModelsOnFlag`, the
whole `modelSettings` subtree, and `env` names matching `MODEL|EFFORT|THINK|BUDGET|REASON`.

**Absence vs null.** In `events`, an absent key is SQL `NULL`; a `null` value is the text `'null'`.

**Connections** come from the Organon's tested `sqlite-connection-setup` (WAL, foreign keys,
busy_timeout, `synchronous=NORMAL`, explicit `BEGIN IMMEDIATE`), vendored as `sqlite_setup.py` —
`claude-config` `rules/python.md` requires those pragmas on every connection. Opening an
already-current database takes no write lock at all, and `Store(..., read_only=True)` opens
`mode=ro` + `query_only`, so a future `cgw report` can never block or be blocked by `cgw watch`.
Schema DDL runs as individual statements, not `executescript`, which would commit the surrounding
transaction out from under it.

**State rows are written only where they differ**, computed inside the transaction from what is
stored. A no-op commit of all 2,095 keys rewrites 0 rows in 4 ms.

## Alternatives considered

- **Per-index array keys** (what the jq hook does, since `paths` walks arrays): inserting one
  entry into a 30-server denylist would emit ~30 "changed" events plus one "added". Phase 3 infers
  what flags do by clustering flips; that noise would swamp it.
- **Sorting arrays before storing**: equally quiet, but then the stored value is not what Claude
  Code actually wrote. Comparing order-insensitively while storing faithfully gets both.
- **Tracking both flag caches**: 3,500 keys of state to catch a divergence that has never
  happened. One boolean answers the same question.
- **`effortLevel`-only settings scope** (as `AGENTS.md` had it): would have missed
  `switchModelsOnFlag` and every `autoCompactWindow`, and the top-level key it did name is not
  even present.
- **Tracking all of `env`**: pulls in `BASH_MAX_OUTPUT_LENGTH` and `MAX_MCP_OUTPUT_TOKENS`, which
  are output-size knobs, not effort. Hence "TOKEN" is deliberately not a match term — accepted
  cost: a future `*_TOKENS` effort variable would be missed until the regex is widened.

## Consequences

- 1,750 flags flatten to 2,095 tracked keys; parse plus extract of the live 299 KB file takes
  about 4 ms, so the debounced read is cheap enough to run on every write burst.
- A flag that changes from an object to a scalar emits a "removed" for each of its old subkeys
  plus an "added" for the flag itself. Correct, but a report should group events by flag name.
- The `env` regex and the tracked-settings list are policy, not logic; both live as named
  constants in `extract.py` so widening them is a one-line change.
- Escaping means a key is no longer a plain `str.split(".")` away from its path. Nothing needs to
  parse one yet; a reporter that groups events by flag will need an unescaping split.
- `MalformedSource` is raised, not logged: stage B's watch loop must catch it, skip that burst and
  leave the stored state alone.
