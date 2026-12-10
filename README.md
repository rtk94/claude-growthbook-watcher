# claude-growthbook-watcher

Claude Code receives feature flags from Anthropic's GrowthBook server and caches them in
`~/.claude.json`. They change without notice, and some of them change how your sessions run.
`cgw` watches that cache and your model/effort settings, and logs every change with its most
likely cause:

- `server`: the flag cache was refetched (with the Claude Code version that fetched it)
- `command`: a `/model` or `/effort` command in a session transcript within 15 s of the write
- `startup_gap`: the change happened while the watcher was not running
- `unknown`: none of the above

```
$ cgw report --since 24h
2026-12-10 (Thursday)
  01:26:07  flags     flags.tengu_zippy_parasol: False -> True  [server]
  01:31:38  settings  model: 'claude-opus-5' -> 'opus'  [command]

2 changes, 2 keys, attributed to: command, server
```

It never writes to any Claude Code file. Claude Code rewrites them concurrently, so the watcher
only reads them, and the systemd unit it installs mounts them read-only as a second guard.

## Requirements

- Linux (it uses inotify; it falls back to polling where inotify is unavailable)
- Python 3.13 and [uv](https://docs.astral.sh/uv/)
- systemd user services, to run it in the background (optional)

## Install and run

```bash
git clone https://github.com/rtk94/claude-growthbook-watcher
cd claude-growthbook-watcher
uv sync
uv run cgw watch --once        # one pass: record a baseline, print what changed, exit
uv run cgw install-unit        # write ~/.config/systemd/user/cgw.service (does not start it)
systemctl --user enable --now cgw
```

`install-unit` prints the `systemctl` line rather than running it. To customise the unit, use a
drop-in (`systemctl --user edit cgw`); `install-unit` will not overwrite a unit you edited unless
you pass `--force`.

## Reading the log

```bash
uv run cgw report                                  # whole timeline, oldest first
uv run cgw report --since 7d --source settings     # model/effort changes this week
uv run cgw report -v --key 'flags.tengu_*'         # with attribution detail and fetch times
uv run cgw report --limit 20                       # the 20 newest changes
```

`--since` takes `30m`, `24h`, `7d`, a date (local midnight) or a full timestamp. The report opens
the database read-only, so it never blocks the running service.

The database is `~/.local/share/claude-growthbook-watcher/cgw.db`. Set `CGW_DB` or pass `--db` to
use another path.

## What is tracked

- Every flag in `cachedGrowthBookFeatures`, flattened to `flags.<name>.<sub>` keys, plus
  `cachedExperimentData` and the `unpin*LaunchEffort` keys.
- From `~/.claude/settings.json`: `model`, `effortLevel`, `autoCompactWindow`,
  `switchModelsOnFlag`, the `modelSettings` subtree, and `env` variables whose names match
  `MODEL|EFFORT|THINK|BUDGET|REASON`.

Only changes are stored, not full snapshots. Nothing from your prompts or transcripts is stored;
transcripts are only searched for the `/model` and `/effort` commands used in attribution.

## Development

```bash
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
```

`AGENTS.md` describes the architecture, `docs/adr/` the decisions, and `docs/STATUS.md` the
history. Planned next: per-session metrics from transcripts joined to the flag state, then
analysis of what individual flags do.

## License

MIT
