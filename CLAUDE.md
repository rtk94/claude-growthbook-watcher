@AGENTS.md

## Claude-specific

- Workflow for non-trivial changes: `architect` → `test-writer` → `implementer` → `reviewer` → commit.
- Verify against the real `~/.claude.json` read-only (copy it into a temp dir for anything that
  mutates). The in-session warning hook this complements is
  `<dotfiles repo>/hooks/flag-watch.sh`.
- Remote is Forgejo (`rich/claude-growthbook-watcher` on <private-forge>); open PRs via its API,
  not `gh`.
