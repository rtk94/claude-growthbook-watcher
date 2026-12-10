#!/usr/bin/env bash
# PostToolUse(Edit|Write): fast per-file lint/type gate. Exit 2 feeds stderr back to Claude.
# Generalized from argus. Edit the CHECKS for this project's stack. Keep it fast (<5s): no full test suite.
set -u
f=$(jq -r '.tool_input.file_path // empty')
[[ -z "$f" || ! -f "$f" ]] && exit 0
root=${CLAUDE_PROJECT_DIR:-$PWD}
report=""; failed=0
run() { local label=$1; shift; local out; if ! out=$("$@" 2>&1); then report+=$'\n['"$label"$']\n'"$out"; failed=1; fi; }
case "$f" in
  *.py)  run ruff uv run --project "$root" ruff check "$f" ;;                    # add: run mypy uv run mypy "$f"
  *.sh)  command -v shellcheck >/dev/null && run shellcheck shellcheck "$f" ;;
  *.ts|*.tsx|*.js) [ -x "$root/node_modules/.bin/eslint" ] && run eslint "$root/node_modules/.bin/eslint" "$f" ;;
  *.kt)  : ;;                                                                   # ktlint is slow; rely on gradle in review
esac
if (( failed )); then
  { echo "Quality gate failed on $f:$report"; echo "Fix the root cause. Don't suppress the warning."; } >&2
  exit 2
fi
exit 0
