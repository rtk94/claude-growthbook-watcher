# Status

## Phases

1. **Collector** (next): `cgw watch` + SQLite event log + `cgw report` timeline, systemd user
   unit, auditd attribution when the rule exists. Also: add `model` to claude-config's flag-watch hook.
2. **Behavior data**: per-session metrics from `~/.claude/projects/**/*.jsonl` (model, effort,
   tokens, tool calls, turns, compactions, errors), joined to the flag state at session start.
3. **Inference**: flip clustering, before/after comparisons with sample sizes, flag-string diffs
   between Claude Code binaries.

## Log

- 2026-12-09: scaffolded (template, uv package, ADR 0001). Origin: claude-config PR #1 flag-watch hook.
