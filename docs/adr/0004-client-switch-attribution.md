# 0004. Attributing flag writes that undo another client's fetch

Date: 2026-12-10 · Status: accepted · Builds on [0001](0001-stack.md), [0002](0002-flattening-and-tracked-keys.md)

## Context

Every Claude Code client on a machine stores its GrowthBook flags in the same `~/.claude.json`,
and each refetches about hourly. The server does not give every client the same flags. On
2026-12-10 the event log recorded 28 consecutive "server pushes" between 01:26 and 13:14 local
time that each changed 130 to 180 keys. Only 240 distinct keys were involved: one set of about 40
keys appeared while another set of about 29 vanished, and the next write did exactly the reverse.

The cause was two clients taking turns, the CLI and the Claude Code built into Claude Desktop.
Desktop's writes carried a Desktop experiment (`tengu_cowork_chrome_automode_default`); the CLI's
carried usage-limit text (`tengu_toasty_breeze.*`) and model entries the Desktop writes lacked.
A controlled repeat, with both clients signed into the same account and running the same version
(2.1.341), reproduced it:

| Local time | Writer  | Effect |
|---|---|---|
| 16:21 | Desktop | 69 changes |
| 16:43 | CLI     | reversed 68 of those 69 exactly, plus 4 unrelated changes |
| 17:22 | Desktop | repeated 68 of its 16:21 changes exactly |

So client identity alone splits the flag set; account and version can add to it.

Two parts of the current attribution are wrong for these writes:

1. `server` claims Anthropic changed the flags. The fetch time did move forward, but what changed
   is which client fetched last.
2. `cc_version` is the *installed* CLI version (one `readlink`), not the version of the process
   that wrote. Desktop runs its own copy (`~/.config/Claude/claude-code/<version>/<hash>/claude`).

## Decision

**Reversal check.** When a flag pass would be attributed `server`, compare its changes with the
flag passes of the previous 6 hours. A change *reverses* an earlier change to the same key when
its old value equals the earlier new value and its new value equals the earlier old value
(compared with `values_equal`, absence included). Pick the earlier pass with the most reversed
changes. If it accounts for at least 5 changes and at least half of this pass's changes, the
reversed changes are attributed `client_switch`, with a detail naming that pass (time and event
id) and the count, e.g. `reverses 68 of 72 changes from the pass at 2026-12-10T21:21:53.478533+00:00 (#3703)`.
The pass's other changes keep `server`. Attribution becomes per event rather than per pass;
`Store.commit` accepts per-key overrides. A pass that is not a `server` pass (`unknown`,
`startup_gap`) is left alone.

**Running clients.** Each flag pass that writes events adds the Claude Code processes running at
that moment to its detail, e.g. `clients: cli 2.1.341 x2, desktop 2.1.341`. They come from
`readlink /proc/<pid>/exe` over the user's own processes; nothing is spawned. The executable path
says the client and version:

| Path | Client |
|---|---|
| `.../claude/versions/<version>` | `cli` |
| `.../Claude/claude-code/<version>/<hash>/claude` | `desktop` |
| `.../anthropic.claude-code-<version>-<platform>/resources/native-binary/claude` | `vscode` |

A path ending in ` (deleted)` (a binary removed by an update while running) still counts.

Inside the installed service that `readlink` fails with EACCES for every process: `PrivateTmp`
and `ReadOnlyPaths` put the unit in its own namespaces, and `/proc/<pid>/exe` needs ptrace-level
access across them. `/proc/<pid>/cmdline` stays readable, so the scan falls back to its first word.
Desktop starts its binary by full path, so its version survives; the CLI starts as plain `claude`,
so the service always records it as `cli ?`; the installed CLI version is still in `cc_version`. Measured under the unit's settings with both clients open:
`clients: cli ?, desktop 2.1.341` (outside the sandbox: `cli 2.1.341, desktop 2.1.341`). A
process that cannot be read at all is counted, and when nothing was found and some processes were
unreadable the detail says `unknown`, never `none running`. The sandbox stays: it is the
kernel-level guard for the read-only rule.

**No schema change.** Both go in the existing `attribution` and `detail` columns, so this needs no
migration and an older build can still read the database.

## Alternatives considered

- **Exact state fingerprints** (label a pass when the whole flag state equals a recent one): fails
  on the real data. Desktop's 17:22 write matched its 16:21 write in 68 of 69 changes, because the
  server changed one key in between, so the full states never repeat exactly.
- **Labelling the whole pass**: the CLI's 16:43 write also carried 4 real changes; a pass-level
  label would hide them.
- **Relabelling the earlier pass once it is reversed**: events are a log of what was known when
  written. The first write of a flip series keeps `server`; the reversal that follows names it.
- **Attributing by running clients alone**: a short-lived client (`claude -p`) can fetch and exit
  before the pass runs, and two clients running says nothing about which one wrote.
- **A hash of `oauthAccount.accountUuid` per pass**: would show `/login` switches, but the
  controlled repeat shows the flapping without any account change. Deferred.

## Consequences

- `cgw report` no longer shows client flapping as server pushes, and the remaining `server`
  events are closer to real server changes. Older events are not rewritten.
- The first write of each flip series stays `server`, as above.
- False positive: a real server rollback within 6 hours of a rollout is labelled `client_switch`.
  The detail names the pass it reverses and the clients running, so a reader can judge. Revisit
  if a rollback is ever confirmed.
- `/proc` scanning is Linux-only, like the rest of `cgw`. A client run through `node` (an npm
  install) is not recognised and is not listed. Under the service the CLI's version is unknown;
  any other process started as plain `claude` would be counted as the CLI.
- The thresholds (6 h, 5 changes, half the pass) come from one day of data. Replaying that day's
  38 flag passes: 26 become `client_switch`, each reversing 64 to 172 changes, and the 12 that
  stay `server` are the first write of the overnight series and passes of 1 to 43 changes. The
  longest gap inside a flip series was 62 minutes; Desktop's first write of the afternoon undid a
  CLI write from 4 hours earlier and was still caught.
