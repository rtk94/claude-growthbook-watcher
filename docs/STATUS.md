# Status

## Phases

1. **Collector** (in progress): `cgw watch` + SQLite event log + `cgw report` timeline, systemd
   user unit, auditd attribution when the rule exists. Also: add `model` to claude-config's
   flag-watch hook.
   - Stage A (done): `extract`, `diff`, `store`.
   - Stage B (next): `watch` loop, `cli`, startup-gap events, Claude Code version lookup.
   - Stage C: `cgw report`, `cgw install-unit`, verify on the live service.
2. **Behavior data**: per-session metrics from `~/.claude/projects/**/*.jsonl` (model, effort,
   tokens, tool calls, turns, compactions, errors), joined to the flag state at session start.
3. **Inference**: flip clustering, before/after comparisons with sample sizes, flag-string diffs
   between Claude Code binaries.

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
