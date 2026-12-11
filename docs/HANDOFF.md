# Handoff: 2026-12-10

## Where things stand
v0.2.0 is released (tag + GitHub release). Since then `main` gained the journal-line fix (#20),
`cgw --version` (#22), and prompt attribution (ADR 0005, #24): settings changes made through
Claude Code's own prompts are `prompt`, and `unknown` settings changes are refined to `prompt` or
`session_start` within 5.5 min. The service runs `cbc7f30` (`cgw --version` still says 0.2.0;
the version was not bumped). Unreleased changes are listed in CHANGELOG `[Unreleased]`.

## Verified vs built
- Verified: 928 tests, ruff clean; mutation checks on every new guard; layer 1 on copies of the
  real `~/.claude.json` and `settings.json`; layer 2 by replaying the real 19:47 UTC change
  against the real transcripts and `/proc`; deployed, `prompts` baseline of 4 counts, 0 events.
  `client_switch` verified live earlier (68 events at 23:21 UTC).
- Built, not verified live: a real `prompt` or `session_start` attribution in the service. Watch
  `cgw report -v --source settings`. The other account (asked but not answered) is the likely
  first `prompt`.

## Next step
Issue #19: write an ADR for joining each request to the flag state of the client that made it
(`sessions.entrypoint` is `cli` / `claude-desktop`; passes can be matched to a client by their
flag set). ADR first, no code.

## Then
- Decide when to cut v0.3.0 (CHANGELOG `[Unreleased]` already has three entries).
- Phase 3 (#2): a flip-impact report over `session_metrics` (cache tokens, tool errors, retries,
  compactions) around real `server` changes, once #19 makes the join trustworthy.
- Reddit post draft (path in `CLAUDE.local.md`), pinned to `@v0.2.0`. A suggested reply
  to the velvet_hammer commenter was given in chat; velvet_hammer has only ever flipped between
  clients (true for the CLI, false for Desktop), never server-side.

## Open questions / blockers
- None blocking. #19 needs design decisions (how to attribute a pass to a writer when both
  clients fetch within seconds; VS Code; older transcripts).

## Gotchas learned this session
- Mutation testing: run with `PYTHONDONTWRITEBYTECODE=1`. A mutant restored within the same
  second at the same size left a stale `.pyc` that looked like a real bug.
- `systemd-run` probes of the service sandbox: `PrivateTmp` hides `/tmp`, so put the probe script
  under `~/.cache`; `%h` is not expanded there, pass `$HOME` paths.
- File mtimes come from the kernel's coarse clock and can read a few ms early.
- Parallel PRs that each add to CHANGELOG `[Unreleased]` conflict; merge `main` into the second.
- AGENTS.md is at its 150-line limit; any addition needs an equal trim.
- `gh pr edit` fails on a Projects-classic GraphQL error; use `gh api -X PATCH .../pulls/N`.
- guard.sh blocks `rm -rf` in `$HOME` and any command mixing `rm -rf` with `~/.claude.json`.
