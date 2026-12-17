# claude-growthbook-watcher

[![CI](https://github.com/rtk94/claude-growthbook-watcher/actions/workflows/ci.yml/badge.svg)](https://github.com/rtk94/claude-growthbook-watcher/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.13+](https://img.shields.io/badge/python-3.13%2B-blue.svg)
![Platform: Linux](https://img.shields.io/badge/platform-Linux-lightgrey.svg)

**Know when Claude Code changes underneath you.**

Claude Code receives feature flags from Anthropic's [GrowthBook](https://www.growthbook.io/) server
and caches them in `~/.claude.json`. There are about 1,750 of them, mostly with opaque names
like `tengu_velvet_hammer_*`. They change without notice, and some of them change how your sessions
run. `cgw` watches that cache and your model/effort settings, logs every change with its most
likely cause, and is building toward evidence about what individual flags actually do.

```
$ cgw report --since 24h
2026-12-10 (Thursday)
  01:26:07  flags     flags.tengu_zippy_parasol: False -> True  [server]
  01:31:38  settings  model: 'claude-opus-5' -> 'opus'  [command]

2 changes, 2 keys, attributed to: command, server
```

> Not affiliated with or endorsed by Anthropic. `cgw` only reads files Claude Code already keeps
> on your machine; it never talks to Anthropic's servers and never modifies Claude Code's files.

## Contents

- [Why](#why)
- [What it does today](#what-it-does-today)
- [Install](#install)
- [Usage](#usage)
- [How it works](#how-it-works)
- [Safety and privacy](#safety-and-privacy)
- [Project status](#project-status)
- [Roadmap](#roadmap)
- [Long-term goals](#long-term-goals)
- [Contributing](#contributing)
- [FAQ](#faq)
- [License](#license)

## Why

If Claude Code starts behaving differently, such as thinking less, compacting earlier, or
refusing more, the cause might be you, a new Claude Code version, the model, or a flag flipped on
the server. Without a record, you can't tell which. `cgw` keeps that record, so "did something
change?" has an answer with a timestamp and a likely cause.

## What it does today

- **Watches** the flag cache (`cachedGrowthBookFeatures`, `cachedExperimentData`, the
  `unpin*LaunchEffort` keys) and your settings (`model`, `effortLevel`, `autoCompactWindow`,
  `switchModelsOnFlag`, `modelSettings`, and `env` variables named like
  `MODEL|EFFORT|THINK|BUDGET|REASON`).
- **Logs every change within seconds**, as a diff: about 2,100 tracked keys, stored as changes
  only, not snapshots.
- **Attributes each change** to its most likely cause:

  | Attribution | Meaning |
  |---|---|
  | `server` | The flag cache was refetched with new flags (see the next point for what changed per client) |
  | `client_switch` | The flag cache was refetched, but by a different Claude Code client: the change undoes a fetch from the last 6 hours. The CLI and Claude Desktop share the cache and get different flags ([ADR 0004](docs/adr/0004-client-switch-attribution.md)) |
  | `command` | A `/model` or `/effort` command in a session transcript within 15 s of the write |
  | `prompt` | You accepted one of Claude Code's own prompts, such as the offer to change the auto-compact window. Claude Code keeps a list of the accounts that answered; `cgw` stores only its length ([ADR 0005](docs/adr/0005-prompt-attribution.md)) |
  | `session_start` | A settings change made after Claude Code launched but before the new session's first prompt (within 5 minutes), most likely a startup prompt you accepted. An inference: the change is first logged as `unknown`, then refined once the session's transcript appears ([ADR 0005](docs/adr/0005-prompt-attribution.md)) |
  | `startup_gap` | The change happened while `cgw` wasn't running |
  | `unknown` | None of the above |

- **Tells Claude Code clients apart.** The CLI, headless runs (`claude -p`) and Claude Desktop share
  one flag cache but are served different flag sets, so the cache flips between them about once an
  hour. `cgw ingest`
  assigns each fetch to the client and version that wrote it, and keeps a flag timeline per client.
  A per-client `server` change means that client's own flags changed since its previous fetch.
  On the author's machine this turned 4,013 cache-level changes in one day into 228 real ones
  ([ADR 0006](docs/adr/0006-per-client-flag-state.md)).
- **Reports** a timeline you can filter by key, source and time.
- **Shows in your status line** whether the collector is running and what it caught lately
  (`cgw status`, `cgw-statusline`).
- **Compares requests around each flag change** (`cgw impact`, experimental): per model and
  effort, with sample sizes and uncertainty. On a young log it mostly says there isn't enough data
  yet, and says why ([ADR 0007](docs/adr/0007-cgw-impact.md)).
- **Runs as a systemd user service** that mounts Claude Code's files read-only.

## Install

Requirements: Linux, Python 3.13+, [uv](https://docs.astral.sh/uv/). systemd is optional, for
running in the background.

```bash
uv tool install --python 3.13 git+https://github.com/rtk94/claude-growthbook-watcher@v0.3.0
cgw watch --once               # one pass: record a baseline, print what changed, exit
cgw install-unit               # write the systemd user units (does not start them)
systemctl --user daemon-reload
systemctl --user enable --now cgw
systemctl --user enable --now cgw-ingest.timer cgw-backup.timer   # optional, see below
```

`install-unit` writes five files under `~/.config/systemd/user/`: `cgw.service` (the watcher),
`cgw-ingest.service` and `cgw-ingest.timer` (transcript ingest every 15 minutes), and
`cgw-backup.service` and `cgw-backup.timer` (a daily backup into
`~/.local/share/claude-growthbook-watcher/backups`, newest 7 kept). The timers are optional; the
watcher does not need them.

To upgrade, run the same `uv tool install` with `--force` and the new release tag (or `@main`
for unreleased changes), then `systemctl --user restart cgw`. Releases are listed on the
[releases page](https://github.com/rtk94/claude-growthbook-watcher/releases).

Install the service from a fixed copy like this, not from a development checkout: the unit runs
whichever `cgw` you ran `install-unit` with, and a checkout's `cgw` follows whatever branch is
checked out at the next restart.

`install-unit` prints the `systemctl` lines rather than running them. To customise the unit, use a
drop-in (`systemctl --user edit cgw`); `install-unit` will not overwrite a unit you edited unless
you pass `--force`.

macOS and WSL2 are not supported yet; see [#4](https://github.com/rtk94/claude-growthbook-watcher/issues/4)
and [#5](https://github.com/rtk94/claude-growthbook-watcher/issues/5) if you'd like to help.

## Usage

```bash
cgw report                                  # whole timeline, oldest first
cgw report --since 7d --source settings     # model/effort changes this week
cgw report -v --key 'flags.tengu_*'         # with attribution detail and fetch times
cgw report --limit 20                       # the 20 newest changes
cgw watch --once                            # one pass in the foreground
```

`--since` takes `30m`, `24h`, `7d`, a date (local midnight) or a full timestamp. The report opens
the database read-only, so it never blocks the running service.

Session metrics come from the transcripts Claude Code keeps. `cgw ingest` reads them into the
database (incrementally; it never writes to them), and `cgw sessions` lists each session with its
model and effort, token and tool counts, and the flag state it started under:

```bash
cgw ingest                                  # read new transcript lines
cgw sessions --since 7d                     # one block per session, oldest first
cgw sessions -v --project '*myproject*'     # per-model rows, top tools, cost, request configs
cgw backup ~/cgw-backups                    # consistent gzipped copy, newest 7 kept
cgw backup ~/cgw-backups --keep 14 --scrub  # keep 14; scrub project names and paths for sharing
```

`sessions -v` also shows each session's request configs (a hash of the model, token limit, effort,
thinking mode and beta list a request was sent with), and which betas a later config added (`+`)
or dropped (`-`) against the first. `cgw backup` uses SQLite's online backup, so it is safe while
the watcher and ingest run; it writes `cgw-<UTC stamp>.db.gz` with mode 0600 and checks integrity
before writing. Restore with `gunzip -c cgw-<stamp>.db.gz > cgw.db` while the service is stopped.

The flags line shows the flag state of the session's own client, for example
`flags cli #4840 (settled #4840, 0 changes during)`: the watermark of that client's latest fetch
when the session started, once it settled, and how many server changes that client got during
the session. When the state can't be known it says why instead:

| Shown | Meaning |
|---|---|
| `before log`, `gap?`, `down` | The collector was not watching, so the flag state is unknown |
| `client?` | The session's client has no known flag set (for example the Agent SDK) |
| `pending ingest` | A newer fetch hasn't been assigned to a client yet; the next `cgw ingest` does it |
| `no client state` | This client and version hadn't fetched yet; another client's flags are never borrowed |
| `writer?` | A fetch in between couldn't be assigned, so it might have been this client's |

`-v` adds the cache-level line (`cache flags ...`): the state of the shared cache, whichever
client wrote it. `cgw report -v` also names the writer of each flag pass, for example
`writer: desktop 2.1.335 (only); 6 changes for this client`. `--model GLOB` and `--limit N` also
work.

The database is `~/.local/share/claude-growthbook-watcher/cgw.db`. Set `CGW_DB` or pass `--db` to
use another path. It's plain SQLite, so you can query it directly:

```bash
# the last 10 real server changes, per client (filled in by `cgw ingest`)
sqlite3 -readonly ~/.local/share/claude-growthbook-watcher/cgw.db \
  "SELECT ts, kind, version, key, old_json, new_json FROM client_flag_changes
   WHERE status = 'server' ORDER BY ts DESC LIMIT 10"
```

`events` is the raw log of the shared cache. Its `server` label counts every refetch that changed
the cache, including one client overwriting the other's set. Use `client_flag_changes` to see
what the server actually changed for a client.

### Before and after a flag change (experimental)

```bash
cgw impact                                  # one line per server change, with its verdict
cgw impact -v --since 7d --key 'flags.tengu_*'   # keys, strata, intervals and placebo detail
cgw impact --new-sessions-only              # after a change, count only sessions that started after it
```

For each `server` change of the CLI, `cgw impact` compares the requests served under the flags
before it with those served under the flags after it. It compares like with like (same model,
same effort, main agent or subagent) and never pools them. The uncertainty comes from resampling
whole sessions, because requests in one session are not independent. Keys that changed in one
fetch are one change, never credited one by one.

A verdict is evidence about your log, not a cause:

| Verdict | Meaning |
|---|---|
| `insufficient` | Too little data: a stratum needs 30 requests and 3 sessions on each side |
| `no_evidence` | Nothing moved beyond what chance and the placebos allow |
| `unchecked` | A shift with a clear interval, but fewer than 9 placebos to check it against |
| `shifted` | A shift that exceeds every placebo (comparisons where nothing changed) |
| `suspect` | A large change, or one that mostly undoes a nearby change: it looks like a switch of account, not a rollout. Skipped unless you pass `--include-suspect` |

Expect `insufficient` on a log of days. A placebo is one state of the same client version, split at a
fetch that changed nothing; nine are needed, so `shifted` takes weeks of traffic.
It opens the database read-only.

### Status line

`cgw status` says whether the collector is running and what it has caught lately. It exits 0 when
the collector is running, so scripts can check it. `--line` prints one coloured segment for
Claude Code's status line:

```text
cgw ● 12Δ/24h · last 2h · 3?      running: 12 server flag changes (per key) in 24 h, newest 2 h
                                  ago, 3 changes in 7 days whose cause is still unknown
cgw ✗ down 14m                    no heartbeat for 14 minutes
```

"Running" means the latest heartbeat is under 120 s old. The flag figures come from
`client_flag_changes`, so they update when `cgw ingest` runs. When something is wrong the segment
says what, in red: `no database`, `old schema`, `upgrade cgw`, `unreadable` or `error`.

Claude Code redraws the status line often, so use `cgw-statusline` there, not `cgw status`. It
prints the same segment, cached for 30 s under `~/.cache/claude-growthbook-watcher/`, and only
loads the database code when the cache is stale. A cached line takes about 20 ms. It always
prints a line and exits 0. If cgw is your whole status line, point `~/.claude/settings.json` at it:

```json
"statusLine": { "type": "command", "command": "cgw-statusline" }
```

In your own status line script, add it as one segment. The `timeout` makes sure a stuck database
can never stall your status line:

```bash
seg=$(timeout 1 cgw-statusline 2>/dev/null) || seg=$'\e[31mcgw ✗ unavailable\e[0m'
```

## How it works

```mermaid
flowchart LR
    A["~/.claude.json<br/>flag cache"] --> W
    B["settings.json"] --> W
    W["watch<br/>inotify, debounced"] --> E["extract + flatten<br/>tracked keys only"]
    E --> D["diff<br/>against last state"]
    D --> T["attribute<br/>fetch time, transcripts"]
    T --> S[("SQLite<br/>events")]
    S --> R["cgw report"]
    P["session transcripts"] -.-> T
```

- **Watch.** inotify on each source's parent directory, because Claude Code replaces files by
  rename. A change arrives as a burst of events, so passes are debounced. It falls back to polling
  if inotify is unavailable.
- **Extract and flatten.** Nested flags become dotted keys (`flags.<name>.<sub>`). Arrays are
  single values compared as multisets, so a reorder is not a change. Empty values, `false` and
  `null` are kept, and an absent key stays distinct from a `null` value.
- **Diff.** Type-strict, so `0` → `false` is a change. Only changes are stored.
- **Attribute.** A flag change with a fetch time that moved forward is a `server` push. A fetch
  time going backwards is a restored backup, not a push. Settings changes are matched against
  `/model` and `/effort` entries in recent session transcripts, read from the end and only as far
  back as needed.
- **Per client.** Each flag fetch is assigned to a client kind from 12 flags whose values always
  differ between the CLI and Desktop, or from 11 that mark a headless run (`claude -p`), and to a
  version from launches and running processes.
  Changes are then diffed against that same client's previous fetch. Stored events are never
  rewritten: the per-client tables are rebuilt from them on every `cgw ingest`.
- **Fail safe.** A source that is missing, half-written or malformed is skipped with the stored
  state intact, never treated as "everything was deleted".

Design decisions are recorded in [`docs/adr/`](docs/adr/), and the architecture reference is
[`AGENTS.md`](AGENTS.md).

## Safety and privacy

- **Read-only.** `cgw` never writes to `~/.claude.json`, `~/.claude/` or your settings. Claude
  Code rewrites those files concurrently, and a write could corrupt them. The systemd unit
  enforces this at the kernel level with `ReadOnlyPaths`.
- **Local only.** No network access and no telemetry. The database stays on your machine.
- **No conversation content.** The change log holds flag and setting values. Transcripts are only
  searched for `/model` and `/effort` commands, and their text is never stored.

Found a way `cgw` could write to or leak from those files? Please report it privately; see
[SECURITY.md](SECURITY.md).

## Project status

**Version 0.4.0. Phases 1 and 2 are complete and in daily use, including per-client flag state.
Phase 3, evidence about what individual flags do, has started: `cgw impact` is built and needs
more data before it can say anything.**

| Phase | What | Status |
|---|---|---|
| 1. Collector | Watch, diff, attribute, report, systemd service | ✅ Done, running as a service |
| 2. Session metrics | Per-request metrics from transcripts, joined to each client's flag state | ✅ Done |
| 3. Inference | Evidence about what individual flags do | 🚧 Started: `cgw impact` (experimental), waiting on data ([#2](https://github.com/rtk94/claude-growthbook-watcher/issues/2)) |

Known limitations:

- Linux only, tested on Debian.
- auditd attribution is detection-only; records aren't parsed yet
  ([#3](https://github.com/rtk94/claude-growthbook-watcher/issues/3)).
- Attribution is a best guess: `unknown` means nothing explained the change.

## Roadmap

**Phase 2: session metrics** ([#1](https://github.com/rtk94/claude-growthbook-watcher/issues/1))

- [x] `cgw ingest`: incremental transcript ingest into per-request facts (tokens, tool calls,
  compactions, API errors, retries), with no text stored
- [x] Flag join: link every request to the flag state in effect, with collector coverage tracking
- [x] `cgw sessions`: per-session metrics report
- [x] Ingest on a timer, request settings (betas, limits, thinking mode), `cgw backup`
- [x] Per-client flag state: join each request to its own client's flags, not the shared cache's
  ([#19](https://github.com/rtk94/claude-growthbook-watcher/issues/19))

**Phase 3: inference** ([#2](https://github.com/rtk94/claude-growthbook-watcher/issues/2))

- [ ] Cluster flags that flip together, so effects aren't misattributed (keys changed in one fetch
  are already one change in `cgw impact`; grouping repeated changes is not built)
- [x] Before/after comparisons for a flag flip, with sample sizes: `cgw impact`
  ([ADR 0007](docs/adr/0007-cgw-impact.md)); it needs weeks of traffic to give a verdict
- [ ] Flag-string diffs between Claude Code binaries

**Platform and packaging**

- [ ] macOS ([#4](https://github.com/rtk94/claude-growthbook-watcher/issues/4)), WSL2 ([#5](https://github.com/rtk94/claude-growthbook-watcher/issues/5))
- [ ] `cgw report --json` ([#6](https://github.com/rtk94/claude-growthbook-watcher/issues/6))
- [ ] PyPI release ([#7](https://github.com/rtk94/claude-growthbook-watcher/issues/7))

## Long-term goals

1. **A complete, trustworthy record.** Every change to how Claude Code is configured on your
   machine, logged within seconds with a cause, and nothing missed while the service runs.
2. **Evidence, not folklore, about flags.** When a flag flips, show what measurably changed in
   real sessions, with sample sizes, and say "unknown" when the data doesn't support a conclusion.
3. **Shared knowledge.** A community record of what specific flags appear to do, built from
   observations people can check. Seen a flag change and noticed something? Open a
   [flag observation](https://github.com/rtk94/claude-growthbook-watcher/issues/new?template=flag_observation.yml).
4. **Stay small and safe.** Stdlib-first Python, read-only toward Claude Code, local-only data.

## Contributing

Contributions are welcome: code, testing on other platforms, and flag observations.

- Start with [CONTRIBUTING.md](CONTRIBUTING.md) for setup, workflow and conventions.
- Good first issues are [labelled](https://github.com/rtk94/claude-growthbook-watcher/labels/good%20first%20issue).
- Questions and ideas go in [Discussions](https://github.com/rtk94/claude-growthbook-watcher/discussions).
- This project follows a [Code of Conduct](CODE_OF_CONDUCT.md).

```bash
git clone https://github.com/rtk94/claude-growthbook-watcher && cd claude-growthbook-watcher
uv sync
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
```

## FAQ

**Does this change how Claude Code behaves?** No. It only reads files. It can't flip flags, and
it doesn't contact any server.

**Do I need to run it all the time?** For a complete record, yes, which is what the service is
for. If it wasn't running, the next start records what changed in the meantime as `startup_gap`.

**Can it tell me what a flag does?** Not yet. That is Phase 3. Today it tells you *when* a flag
changed and *what else* changed at the same moment.

**Will it work with Claude Code on the Windows side, outside WSL?** Not today; see
[#5](https://github.com/rtk94/claude-growthbook-watcher/issues/5).

## License

[MIT](LICENSE). See [CHANGELOG.md](CHANGELOG.md) for release history.
