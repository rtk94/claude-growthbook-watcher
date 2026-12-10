# Security policy

`cgw` reads files that hold a user's Claude Code configuration and session transcripts. The
security properties that matter most:

- it never writes to Claude Code's files;
- it never stores conversation text;
- it never sends anything over the network.

## Reporting a vulnerability

Please report privately: use **"Report a vulnerability"** under this repository's
[Security tab](https://github.com/rtk94/claude-growthbook-watcher/security/advisories/new). Only
the maintainers can see the report. Please don't open a public issue for a vulnerability.

Especially in scope:

- any way `cgw` could write to, truncate or replace `~/.claude.json`, `~/.claude/` or the settings
  file;
- any path by which prompt, response, tool or error text reaches the database;
- the generated systemd unit granting more access than it needs.

You can expect an acknowledgement within a week. This is a small volunteer project, so fixes are
best effort, but issues in the areas above will be treated as top priority.

## Supported versions

Only the latest commit on `main` is supported.
