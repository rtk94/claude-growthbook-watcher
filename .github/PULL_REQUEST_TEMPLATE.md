## What and why

<!-- What does this change, and why? Link the issue: "Closes #123". -->

## How I verified it

<!-- Tests added or changed, and what you actually ran. For anything that watches files or
     runs as a service, say what you observed, not just that tests pass. -->

## Checklist

- [ ] Tests added first for new behaviour (or a reproducing test for a bug fix)
- [ ] `uv run pytest -q` passes
- [ ] `uv run ruff check . && uv run ruff format --check .` pass
- [ ] Still read-only toward Claude Code's files, and stores no conversation text
- [ ] Test fixtures are synthetic: no real paths, ids, names or content
- [ ] Docs updated if behaviour or commands changed (`README.md`, `AGENTS.md`)
