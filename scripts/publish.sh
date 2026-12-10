#!/usr/bin/env bash
# Build the public export of this repository and, with --push, publish it to GitHub.
#
# The private repository is never rewritten. Each run clones `main` into a scratch directory,
# rewrites that clone (author emails via a mailmap, private strings in every file and commit
# message via a replacement list), scans the result for anything private, and only then pushes.
# The rewrite is deterministic: the same input history gives the same commit ids, so every
# publish after the first is an ordinary fast-forward push. A push that would not fast-forward
# means the rewrite rules changed; this script refuses it rather than forcing.
#
# The private strings themselves never enter the repository. They live in
#   $CGW_PUBLISH_CONFIG/replacements.txt   git-filter-repo --replace-text rules (literal==>new)
#   $CGW_PUBLISH_CONFIG/mailmap            Name <public> <private> lines
# (default ~/.config/cgw-publish). Every left-hand literal and every private mailmap address is
# also a leak-scan pattern, as are any /home/<name>/ path and any private IPv4 address.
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
public_url=${CGW_PUBLIC_URL:-git@github.com:rtk94/claude-growthbook-watcher.git}
replacements=$config/replacements.txt
mailmap=$config/mailmap

die() { echo "publish: $*" >&2; exit 1; }

command -v git-filter-repo >/dev/null || die "git-filter-repo not found (uv tool install git-filter-repo)"
[[ -r $replacements ]] || die "missing $replacements"
[[ -r $mailmap ]] || die "missing $mailmap"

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
  --replace-message "$replacements")

# Leak scan over every file in every commit, every commit message and every identity.
# Private literals are matched as fixed strings; the generic patterns as regexes, after removing
# the placeholder /home/user that the rewrite itself puts in.
scan=$(mktemp -d)
trap 'rm -rf -- "${scan:?}"' EXIT
{
  grep -v -e '^#' -e '^regex:' -e '^glob:' -e '^[[:space:]]*$' "$replacements" | sed 's/==>.*//'
  grep -o '<[^>]*>[[:space:]]*$' "$mailmap" | tr -d '<> \t'
} >"$scan/fixed"
cat >"$scan/regex" <<'PATTERNS'
/home/[a-z_][a-z0-9_-]*
(^|[^0-9.])(10\.[0-9]{1,3}|192\.168|172\.(1[6-9]|2[0-9]|3[01]))\.[0-9]{1,3}\.[0-9]{1,3}([^0-9.]|$)
PATTERNS

mapfile -t revs < <(git -C "$work" rev-list --all)
git -C "$work" log --all --format='%H %an <%ae> | %cn <%ce>%n%B' >"$scan/log"
hits=$(
  {
    git -C "$work" grep -I -n -F -f "$scan/fixed" "${revs[@]}" -- || true
    grep -n -F -f "$scan/fixed" "$scan/log" || true
    {
      git -C "$work" grep -I -n -E -f "$scan/regex" "${revs[@]}" -- || true
      grep -n -E -f "$scan/regex" "$scan/log" || true
    } | sed -E 's#/home/user([^a-z0-9_-]|$)#\1#g' | grep -E -f "$scan/regex" || true
  } | sort -u
)
if [[ -n $hits ]]; then
  head -50 <<<"$hits" >&2
  die "leak scan found private strings in the export at $work; nothing was pushed"
fi

head=$(git -C "$work" rev-parse HEAD)
count=$(git -C "$work" rev-list --count HEAD)
echo "export: $count commits, main at $head, leak scan clean ($work)"

if ! timeout 60 git -C "$work" fetch -q "$public_url" main 2>/dev/null; then
  echo "public: no main branch at $public_url yet (first publish)"
elif git -C "$work" merge-base --is-ancestor FETCH_HEAD HEAD; then
  echo "public: $(git -C "$work" rev-list --count FETCH_HEAD..HEAD) new commit(s) to publish"
else
  die "public main is not an ancestor of the export: the rewrite rules changed. Not forcing."
fi

if (( push )); then
  timeout 120 git -C "$work" push "$public_url" HEAD:refs/heads/main
  echo "published main at $head"
else
  echo "dry run: rerun with --push to publish"
fi
