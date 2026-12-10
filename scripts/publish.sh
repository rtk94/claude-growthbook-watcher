#!/usr/bin/env bash
# Build the public export of this repository and, with --push, publish it to GitHub.
#
# The private repository is never rewritten. Each run clones `main` into a scratch directory,
# rewrites that clone (author emails via a mailmap, private strings in every file and commit
# message via replacement rules), scans the result for anything private, and only then pushes.
# The rewrite is deterministic: the same input history gives the same commit ids, so every
# publish after the first is an ordinary fast-forward push. A push that would not fast-forward
# means the rewrite rules or the rewrite tool changed; this script refuses it rather than forcing.
# Pin the tool for that reason: uv tool install git-filter-repo==2.47.0
#
# The private strings themselves never enter the repository. They live in
#   $CGW_PUBLISH_CONFIG/replacements.txt  rules for files and messages (literal==>new, regex:...)
#   $CGW_PUBLISH_CONFIG/messages.txt      optional extra rules for commit messages only
#   $CGW_PUBLISH_CONFIG/mailmap           "Name <public> <private>" lines
# (default ~/.config/cgw-publish). Every literal rule and every private mailmap address is also a
# leak-scan pattern (case-insensitive), as are home directories in plain and dash-encoded form
# and private IPv4 addresses. The scan covers every file, path, message and identity in history,
# and the export is refused if history holds any binary file, since those are neither rewritten
# nor scannable.
#
# Usage: scripts/publish.sh            build and scan only (dry run)
#        scripts/publish.sh --push     build, scan, then push main to the public remote
set -euo pipefail

push=0
case "${1:-}" in
  "") ;;
  --push) push=1 ;;
  *) echo "usage: $0 [--push]" >&2; exit 2 ;;
esac

repo=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
config=${CGW_PUBLISH_CONFIG:-$HOME/.config/cgw-publish}
work=${CGW_PUBLISH_WORK:-${XDG_CACHE_HOME:-$HOME/.cache}/cgw-publish/export}
public_url=${CGW_PUBLIC_URL:-https://github.com/rtk94/claude-growthbook-watcher.git}
replacements=$config/replacements.txt
messages=$config/messages.txt
mailmap=$config/mailmap

die() { echo "publish: $*" >&2; exit 1; }

command -v git-filter-repo >/dev/null || die "git-filter-repo not found (uv tool install git-filter-repo==2.47.0)"
[[ -r $replacements ]] || die "missing $replacements"
[[ -r $mailmap ]] || die "missing $mailmap"

# The work directory is deleted on every run, so only ever delete an earlier export.
[[ $work == /* ]] || die "CGW_PUBLISH_WORK must be an absolute path"
if [[ -e $work ]]; then
  [[ -d $work/.git/filter-repo ]] || die "$work exists and is not an earlier export; refusing to delete it"
fi

scan=$(mktemp -d)
trap 'rm -rf -- "${scan:?}"' EXIT

# Scan patterns. Literal rules and private mailmap addresses become fixed strings; each source
# line must yield exactly one, so a rule the parser misreads fails loudly instead of going unscanned.
strip() { sed -e 's/\r$//' -e 's/[[:space:]]#.*$//' -e 's/[[:space:]]*$//'; }
while IFS= read -r line; do
  [[ -z $line || $line == \#* || $line == regex:* || $line == glob:* ]] && continue
  [[ $line == *'==>'* ]] || die "replacement rule without ==>: $line"
  lit=${line%%==>*}
  lit=${lit#literal:}
  [[ -n $lit ]] || die "empty literal in replacement rule: $line"
  printf '%s\n' "$lit"
done < <(strip <"$replacements") >"$scan/fixed"
while IFS= read -r line; do
  [[ -z $line || $line == \#* ]] && continue
  [[ $line =~ \<([^<>]+)\>[[:space:]]*\<([^<>]+)\>$ ]] || die "mailmap line not of the form Name <public> <private>: $line"
  printf '%s\n' "${BASH_REMATCH[2]}"
done < <(strip <"$mailmap") >>"$scan/fixed"
[[ -s $scan/fixed ]] || die "no private literals found in $config; refusing to scan with an empty list"

cat >"$scan/regex" <<'PATTERNS'
/home/[a-z_][a-z0-9_-]*
-home-[a-z_][a-z0-9_]*-
(^|[^0-9.])(10\.[0-9]{1,3}|192\.168|172\.(1[6-9]|2[0-9]|3[01])|100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])|169\.254)\.[0-9]{1,3}\.[0-9]{1,3}([^0-9.]|$)
PATTERNS

cat "$replacements" >"$scan/message-rules"
if [[ -r $messages ]]; then cat "$messages" >>"$scan/message-rules"; fi

# Publish what the private remote has, not unpushed local work.
timeout 60 git -C "$repo" fetch -q origin main
local_main=$(git -C "$repo" rev-parse main)
origin_main=$(git -C "$repo" rev-parse origin/main)
[[ $local_main == "$origin_main" ]] || die "local main ($local_main) differs from origin/main ($origin_main); sync first"

rm -rf -- "${work:?}"
mkdir -p -- "$(dirname "$work")"
git clone -q --no-local --single-branch --branch main --no-tags "$repo" "$work"
git -C "$work" remote remove origin

(cd "$work" && git filter-repo --quiet --force \
  --mailmap "$mailmap" \
  --replace-text "$replacements" \
  --replace-message "$scan/message-rules")

# Binary files are skipped by the rewrite and cannot be scanned as text, so none may be published.
binaries=$(git -C "$work" log --all --numstat --format= | awk -F'\t' '$1 == "-" { print $3 }' | sort -u)
[[ -z $binaries ]] || die "history contains binary files, which are neither rewritten nor scanned: $binaries"

# Leak scan over every file in every commit, every path, every message and every identity.
# grep exits 1 for "no match", which is fine; anything above 1 is a failed scan, never a clean one.
run_grep() {
  local out=$1 rc=0
  shift
  "$@" >>"$out" || rc=$?
  (( rc <= 1 )) || die "leak scan command failed (exit $rc): $*"
}
mapfile -t revs < <(git -C "$work" rev-list --all)
{
  git -C "$work" log --all --format='%H %an <%ae> | %cn <%ce>%n%B'
  git -C "$work" log --all --name-only --format=
} >"$scan/log"
: >"$scan/hits" && : >"$scan/regex-hits"
run_grep "$scan/hits" git -C "$work" grep -i -n -F -f "$scan/fixed" "${revs[@]}" --
run_grep "$scan/hits" grep -i -n -F -f "$scan/fixed" "$scan/log"
run_grep "$scan/regex-hits" git -C "$work" grep -i -n -E -f "$scan/regex" "${revs[@]}" --
run_grep "$scan/regex-hits" grep -i -n -E -f "$scan/regex" "$scan/log"
# /home/user and -home-user- are the placeholders the rewrite itself puts in: remove them, then
# look again, so a real path on the same line still counts.
sed -E -e 's#/home/user([^a-z0-9_-]|$)#\1#gI' -e 's#-home-user-#-#gI' "$scan/regex-hits" >"$scan/regex-rest"
run_grep "$scan/hits" grep -i -E -f "$scan/regex" "$scan/regex-rest"
if [[ -s $scan/hits ]]; then
  sort -u "$scan/hits" | head -50 >&2 || true
  die "leak scan found private strings in the export at $work; nothing was pushed"
fi

head=$(git -C "$work" rev-parse HEAD)
count=$(git -C "$work" rev-list --count HEAD)
echo "export: $count commits, main at $head, leak scan clean ($work)"

rc=0
timeout 60 git -C "$work" ls-remote --exit-code --heads "$public_url" main >/dev/null 2>&1 || rc=$?
case $rc in
  0)
    timeout 60 git -C "$work" fetch -q "$public_url" main
    git -C "$work" merge-base --is-ancestor FETCH_HEAD HEAD \
      || die "public main is not an ancestor of the export: the rewrite changed. Not forcing."
    echo "public: $(git -C "$work" rev-list --count FETCH_HEAD..HEAD) new commit(s) to publish"
    ;;
  2) echo "public: $public_url has no main branch yet (first publish)" ;;
  *)
    (( push )) && die "cannot reach $public_url (exit $rc)"
    echo "public: cannot reach $public_url (exit $rc); does the repository exist yet?"
    ;;
esac

if (( push )); then
  timeout 120 git -C "$work" push "$public_url" HEAD:refs/heads/main
  echo "published main at $head"
else
  echo "dry run: rerun with --push to publish"
fi
