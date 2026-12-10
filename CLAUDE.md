@AGENTS.md

## Claude-specific

- Workflow for non-trivial changes: `architect` → `test-writer` → `implementer` → `reviewer` → commit.
- Verify against the real `~/.claude.json` read-only (copy it into a temp dir for anything that
  mutates).
- Machine-specific notes (remotes, local hook paths) live in the gitignored `CLAUDE.local.md`.
