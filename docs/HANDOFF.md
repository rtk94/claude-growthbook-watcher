# Handoff: 2026-12-11

## Where things stand
Per-client flag state (ADR 0006, #28 + #29) is merged and deployed. The service runs `8ea24e5`
on schema v5. Each flag pass now has a writer profile (client kind plus version), and `server`
means a change since that profile's own previous fetch. The live log goes from 4,013 stored
`server` events to 229 per-profile `server` changes plus 2 flaps. `cgw sessions` shows each
session's own client's flags, and `cgw report -v` names each pass's writer. #19 stays open for its
live criterion. Pre-v5 copy: `cgw.pre-v5.2026-12-11.db` beside the live db (v4, 5,077 events).
`cgw --version` still says 0.2.0.

## Verified vs built
- Verified:
  - 1,246 tests and CI pass, and ruff is clean.
  - On a fresh copy of the live db, every ADR validation number reproduces, and `events` is
    byte-identical.
  - Live after deploy: v5 migration, `writers: 54 passes (cli 29, desktop 25), 0 ambiguous kind,
    0 unresolved version, 2 flaps`, 0 requests joined to another kind or version, the heartbeat
    advancing, and the ingest and backup timers active.
- Built, not yet seen live (ADR 0006 stage 5, needs about a day):
  - 0 `ambiguous_kind` over a full day with both clients running;
  - a fresh `claude` launch assigned by `launch`;
  - a CLI-only hour with Desktop quit.

  Check with `sqlite3 "file:$HOME/.local/share/claude-growthbook-watcher/cgw.db?mode=ro"
  "select status, kind, version, how, count(*) from flag_writers group by 1,2,3,4"`, then close
  #19.

## Next step
Phase 3 (#2): `cgw impact`, a before/after comparison of CLI request metrics around each
`client_flag_changes` `server` group (ADR 0006 Decision 6 gives its inputs). Design it as an ADR
first. Before treating them as rollouts, check whether the two biggest changes (cli 2.1.341,
10:17 UTC with 42 keys and 19:45 UTC with 43 keys) were account switches (#26).

## Then
- Cut v0.3.0 (CHANGELOG `[Unreleased]` has four entries).
- #31: `session_metrics` takes about 67 s on a synthetic year, mostly in `session_base`. It is fine
  today (0.18 s for 24 h) but needs work before Phase 3 runs over months.
- #26 account fingerprint, #27 `clientDataCacheSlots` cross-check.
- Reddit post draft (path in `CLAUDE.local.md`). velvet_hammer has no per-profile change at all.

## Open questions / blockers
- None blocking.

## Gotchas learned this session
- Mutation testing: run with `PYTHONDONTWRITEBYTECODE=1`.
- Views are created only inside migrations. Any change to view SQL needs a schema bump once the
  current version is deployed. v5 is deployed now.
- `asdict` deep-copies the `diff.MISSING` sentinel, so compare normalised values, not dataclasses.
- `/usr/bin/time` is not installed. Use the shell's `time`.
- AGENTS.md is at its 150-line limit; any addition needs an equal trim.
- `gh pr edit` fails on a Projects-classic GraphQL error; use `gh api -X PATCH .../pulls/N`.
- guard.sh blocks `rm -rf` in `$HOME` and any command mixing `rm -rf` with `~/.claude.json`.
