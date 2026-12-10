# Contributing

Thanks for your interest. Contributions of every size are welcome: bug reports, testing on a
platform we haven't tried, flag observations, documentation and code.

## Ways to help

- **Report a bug.** Use the bug report template. Include `cgw --help` output if it fails to start,
  your Claude Code version, and your OS.
- **Share a flag observation.** Seen a flag flip and noticed something change? The flag observation
  template asks for exactly what makes an observation checkable.
- **Try it on another platform.** macOS ([#4](https://github.com/rtk94/claude-growthbook-watcher/issues/4))
  and WSL2 ([#5](https://github.com/rtk94/claude-growthbook-watcher/issues/5)) are untested.
- **Pick up an issue.** [Good first issues](https://github.com/rtk94/claude-growthbook-watcher/labels/good%20first%20issue)
  are scoped to be finishable without knowing the whole codebase. Comment on an issue before
  starting larger work, so effort isn't duplicated.
- **Ask or suggest** in [Discussions](https://github.com/rtk94/claude-growthbook-watcher/discussions).

## Setup

You need Linux, Python 3.13+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/rtk94/claude-growthbook-watcher
cd claude-growthbook-watcher
uv sync
uv run pytest -q                                      # the whole suite takes about 20 s
uv run ruff check . && uv run ruff format --check .   # lint and format
```

Run your development copy with `uv run cgw ...`. Point it at a scratch database with
`CGW_DB=/tmp/cgw-dev.db uv run cgw watch --once` so you never touch the database your installed
service uses.

## How the code is organised

[`AGENTS.md`](AGENTS.md) is the architecture reference: sources, collector, extract, diff,
attribution, store, report and unit, and why each works the way it does. Decisions with
alternatives considered are in [`docs/adr/`](docs/adr/), and the history in
[`docs/STATUS.md`](docs/STATUS.md).

The short version:

- Extraction, diffing and attribution are **pure functions**, tested with fixture JSON.
- I/O stays in thin layers (`watch.py`, `store.py`, `ingest.py`).
- Stdlib first: the only runtime dependency is `inotify_simple`. A new dependency needs a reason.
- Times are stored as UTC ISO-8601; reports show local time.

## Rules that are not negotiable

1. **Never write to Claude Code's files.** `~/.claude.json`, `~/.claude/` and the settings file are
   read-only to this project. Claude Code rewrites them concurrently; a write could corrupt a
   user's state. Open them with `open(path, "rb")`.
2. **Never store conversation text.** Prompts, responses, tool input and output, error messages:
   none of it goes into the database. Store ids, counts, names and codes. There are tests that plant
   a secret string in every free-text field and fail if it reaches any table.
3. **Must work without optional system tools.** auditd, for example, is used when present, never
   required.

## Workflow

1. **Tests first** for new behaviour: write the test, watch it fail, then make it pass. For a bug,
   first write a test that reproduces it.
2. Keep pull requests focused: one change per PR is easier to review and to revert.
3. Make sure `uv run pytest -q` and both ruff commands pass.
4. Fill in the pull request template, including **how you verified** the change. For anything that
   watches files or runs as a service, passing tests are not enough on their own: say what you
   ran and what you saw.

### Test data must be synthetic

This is a public repository. Fixtures must never contain real transcript content, real session
ids, usernames, home directory paths, hostnames or IP addresses. Use `/home/user/...`,
`-home-user-...` and invented ids. The helpers in `tests/synthetic.py` build realistic records
from made-up values.

### The leak scan

Every pull request runs `scripts/leak_scan.py` over its commits. It fails on home directory paths,
private IP addresses and binary files in what the PR adds. Run it yourself before pushing:

```bash
python3 scripts/leak_scan.py -- HEAD --not origin/main
```

To run it on every push, with your own private strings (your email address, hostnames, domains)
listed one per line in `~/.config/cgw-leak/patterns.txt`:

```bash
git config core.hooksPath scripts/hooks
```

Also check that your commits don't carry an address you'd rather keep private: GitHub's
"Keep my email addresses private" setting gives you a `noreply` address to commit with.

## Commit messages

Write the subject in the imperative ("Add report --json", not "Added"), under about 70
characters. Use the body to explain *why*, and what was verified.

## AI-assisted contributions

Welcome. The repository includes `AGENTS.md` and `CLAUDE.md` so coding agents can work here
effectively. The same rules apply to an agent's work as to anyone's: you're responsible for what
you submit, tests must pass, and the verification section of the PR should describe what was
actually run, not what the agent said it ran.

## Code of Conduct

This project follows the [Contributor Covenant](CODE_OF_CONDUCT.md). Be kind, assume good faith,
and keep discussion about the work.
