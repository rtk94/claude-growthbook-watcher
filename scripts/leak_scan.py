#!/usr/bin/env python3
"""Refuse to publish commits that carry private data.

Scans exactly what pushing a set of commits would publish: every added line, every file path,
every commit message and every author and committer identity. Lines a commit removes are not
scanned, since they are already public or never were.

    scripts/leak_scan.py -- <git rev-list arguments>
    scripts/leak_scan.py -- HEAD --not origin/main          # what a PR adds

Two kinds of patterns:

* Generic, always on: home directory paths (`/home/<name>/`, and the dash-encoded form Claude Code
  uses for project folders, `-home-<name>-`) and private IPv4 addresses (10/8, 172.16/12,
  192.168/16, 100.64/10, 169.254/16). The placeholders `/home/user` and `-home-user-` are allowed.
* Private literals, one per line, matched regardless of case, from `--patterns FILE` or
  `$CGW_LEAK_PATTERNS`, else `~/.config/cgw-leak/patterns.txt` if it exists. Keep that file outside
  the repository: it is the list of things that must not be published.

Binary files can't be scanned, so adding one is a finding too.

Exit status: 0 clean, 1 findings, 2 the scan could not run. A scan that could not run is never
reported as clean.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

GENERIC = {
    "home directory": re.compile(r"/home/[a-z_][a-z0-9_-]*", re.IGNORECASE),
    "home directory (dash-encoded)": re.compile(r"-home-[a-z_][a-z0-9_]*-", re.IGNORECASE),
    "private IPv4 address": re.compile(
        r"(?<![0-9.])"
        r"(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01])|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])"
        r"|169\.254)\.\d{1,3}\.\d{1,3}"
        r"(?![0-9.])"
    ),
}
# What the rewrite and the docs use in place of a real home directory.
PLACEHOLDERS = re.compile(r"/home/user(?![a-z0-9_-])|-home-user-", re.IGNORECASE)

DEFAULT_PATTERNS = Path.home() / ".config" / "cgw-leak" / "patterns.txt"
GIT_TIMEOUT = 120


class ScanError(Exception):
    """The scan could not run; never to be mistaken for a clean result."""


@dataclass(frozen=True)
class Finding:
    commit: str
    where: str
    kind: str
    text: str

    def __str__(self) -> str:
        return f"{self.commit[:12]} {self.where}: {self.kind}: {self.text.strip()[:160]}"


def git(repo: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=GIT_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ScanError(f"git {args[0]}: {exc}") from exc
    if result.returncode != 0:
        raise ScanError(f"git {' '.join(args[:3])} failed: {result.stderr.strip()}")
    return result.stdout


def load_literals(explicit: str | None) -> list[str]:
    if explicit is not None:
        path = Path(explicit)
        if not path.is_file():
            raise ScanError(f"patterns file not found: {path}")
    else:
        path = Path(os.environ.get("CGW_LEAK_PATTERNS") or DEFAULT_PATTERNS)
        if not path.is_file():
            return []
    literals = []
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            literals.append(line.lower())
    return literals


def match(text: str, literals: list[str]) -> Iterator[str]:
    """The kinds of private data in one line of text."""
    lowered = text.lower()
    if any(literal in lowered for literal in literals):
        yield "private literal"
    rest = PLACEHOLDERS.sub("", text)
    for kind, pattern in GENERIC.items():
        if pattern.search(rest):
            yield kind


def commits(repo: Path, revs: list[str]) -> list[str]:
    return git(repo, "rev-list", *revs).split()


def scan_commit(repo: Path, sha: str, literals: list[str]) -> Iterator[Finding]:
    ident = git(repo, "show", "-s", "--format=%an <%ae>%n%cn <%ce>", sha)
    for line in ident.splitlines():
        for kind in match(line, literals):
            yield Finding(sha, "identity", kind, line)

    message = git(repo, "show", "-s", "--format=%B", sha)
    for line in message.splitlines():
        for kind in match(line, literals):
            yield Finding(sha, "message", kind, line)

    # --root so the first commit is compared with the empty tree; -m so merge commits that
    # resolve conflicts with new text are not skipped.
    numstat = git(repo, "show", "--root", "-m", "--first-parent", "--numstat", "--format=", sha)
    for line in numstat.splitlines():
        added, _, rest = line.partition("\t")
        _, _, path = rest.partition("\t")
        if not path:
            continue
        for kind in match(path, literals):
            yield Finding(sha, path, kind, path)
        if added == "-":
            yield Finding(sha, path, "binary file", "binary files can't be scanned")

    patch = git(
        repo, "show", "--root", "-m", "--first-parent", "--format=", "--no-color", "-U0",
        "--no-ext-diff", sha,
    )  # fmt: skip
    path = "?"
    for line in patch.splitlines():
        if line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else line[4:]
            continue
        if line.startswith("+") and not line.startswith("+++"):
            for kind in match(line[1:], literals):
                yield Finding(sha, path, kind, line[1:])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=".", help="repository to scan (default: current)")
    parser.add_argument("--patterns", help="file of private literals, one per line")
    parser.add_argument("revs", nargs="*", help="git rev-list arguments, after --")
    args = parser.parse_args(argv)
    if not args.revs:
        parser.error("give the commits to scan as rev-list arguments: -- HEAD --not origin/main")

    try:
        repo = Path(args.repo)
        literals = load_literals(args.patterns)
        shas = commits(repo, args.revs)
        findings = [f for sha in shas for f in scan_commit(repo, sha, literals)]
    except ScanError as exc:
        print(f"leak scan could not run: {exc}", file=sys.stderr)
        return 2

    source = f"{len(literals)} private literals" if literals else "no private literals"
    if findings:
        for finding in findings:
            print(finding)
        print(f"leak scan: {len(findings)} finding(s) in {len(shas)} commit(s) ({source})")
        return 1
    print(f"leak scan: {len(shas)} commit(s) clean ({source})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
