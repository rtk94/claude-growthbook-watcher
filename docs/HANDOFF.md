# Handoff: 2026-12-11

## Where things stand
cgw has a status-line view (v0.3.0 + #34, #35 on `main`, installed with `uv tool install`).
`cgw status` reports whether the collector is running and what it caught lately; `cgw-statusline`
prints the same line, cached 30 s, for Claude Code's status line. claude-config (Forgejo, `main`)
now depends on cgw: `statusline.sh` shows the segment (`cgw ● 180Δ/24h · last 33m · 9?`) and
`install.sh` installs cgw and enables `cgw.service`, `cgw-ingest.timer`, `cgw-backup.timer`.
The live service still runs schema v5; nothing in this work changed the schema.

## Verified vs built
- Verified:
  - 1,305 tests pass, ruff clean; claude-config's 4 test scripts and shellcheck pass.
  - Live: `cgw status` against the real db (running, exit 0); `cgw-statusline` 18–24 ms on a
    cache hit; the whole status line renders in ~59 ms; `install.sh --check` clean and a real
    `install.sh` run is a no-op; all three units active.
- Built, not seen live: `install.sh` on a fresh machine (only tested with fake uv/cgw/systemctl);
  the upgrade path that restarts the service after replacing a pre-#35 cgw.

## Next step
Phase 3 (#2): `cgw impact`, a before/after comparison of CLI request metrics around each
`client_flag_changes` `server` group (ADR 0006 Decision 6 gives its inputs). Design it as an ADR
first. Before treating them as rollouts, check whether the two biggest changes (cli 2.1.341,
10:17 UTC with 42 keys and 19:45 UTC with 43 keys on 2026-12-10) were account switches (#26).

## Then
- #31: `session_metrics` ~67 s on a synthetic year, mostly `session_base`; fix before Phase 3
  runs over months.
- #26 account fingerprint, #27 `clientDataCacheSlots` cross-check.
- Reddit post draft (path in `CLAUDE.local.md`); could mention the status line.

## Open questions / blockers
- None blocking.
- The 9 `unknown` settings events (2026-12-10 14:47:13, `modelSettings.*.autoCompactWindow`
  `'auto'` → `1000000`) were Rich's own edit. They show as `9?` until they age out of the 7-day
  window (2026-12-17). Nothing records a cause Rich confirms by hand; worth an issue if it recurs.

## Gotchas learned this session
- `guard.sh` blocks pushing to `main` and deleting remote branches; Rich runs those with `!`.
- Forgejo's API needs a login, so Claude can't open PRs there: merge locally (a temporary
  `git worktree` keeps the live claude-config files still) and Rich pushes `main`.
- In claude-config, `git add settings.json` picks up whatever Claude Code wrote (an `autoMode`
  block came along once). Diff it before staging.
- `find` here is `bfs`: no relative `-newermt`. Use `stat -c %Y` and `date +%s`.
- `timeout` sends SIGTERM, which kills Python without running `finally`: print the line before
  any cache write, and sweep orphan temp files.
- `cgw-statusline` must import only the stdlib at module level; a test enforces it.
