# 0001. Stack: Python, uv, SQLite, inotify, systemd user service, optional auditd

Date: 2026-12-09 · Status: accepted

## Context

Claude Code caches about 1,750 GrowthBook flags in `~/.claude.json` and rewrites that file (about
300 KB) many times per session, mostly for unrelated keys. The user's `settings.json` changes
rarely, but its writer can be Rich, the Desktop app, a `/model` or `/effort` command, or a
migration, and nothing records which. On 2026-12-09 six `tengu_velvet_hammer_*` flags flipped and
`model` changed from `opus` to `claude-opus-5` with no known cause. The machine is Debian 13 with
Python 3.13 and uv. `inotify-tools` and `auditd` are not installed, and `sudo` does not work inside
Claude sessions. Later stages must join flag history with per-session metrics from about 1.1 GB of
transcripts.

## Decision

Python 3.13 managed with uv, stdlib `sqlite3` for storage, `inotify_simple` for change detection
(watching each source's parent directory, because Claude Code replaces files by rename), with a
polling fallback, run as a systemd user service. Settings writes are attributed from auditd records
when Rich has installed the audit rule (`-w <settings.json> -p wa -k cgw-settings`); without it the
collector falls back to matching session transcripts, then to `unknown`.

## Alternatives considered

- Polling only: misses changes that are written and reverted between polls, and wakes up for
  nothing most of the time.
- Bash with `inotifywait`: `inotify-tools` is not installed, it is hard to unit-test, and diffing
  nested JSON in jq gets unwieldy past the 40-line flag-watch hook.
- JSONL log instead of SQLite: the correlation stages need queries and joins across events and
  session metrics.
- fanotify for writer attribution: needs `CAP_SYS_ADMIN` for the watcher process itself, so the
  service would have to run as root.

## Consequences

- One runtime dependency (`inotify_simple`); everything else is stdlib, and the extract/diff logic
  can be tested with fixture JSON.
- Exact attribution needs a one-time root step from Rich (install auditd, add the rule), and the
  collector needs read access to the audit log (an `adm` group member or `ausearch` via a rule).
  **How the unprivileged service reads audit records is not yet settled.**
- Linux-only. Revisit if this must run on macOS, or if inotify proves unreliable on this
  filesystem.
