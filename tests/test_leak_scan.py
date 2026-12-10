"""scripts/leak_scan.py and scripts/hooks/pre-push against throwaway git repositories.

Leak strings are assembled at runtime so this file itself never contains one: the scan runs over
every pull request, including the one that adds these tests.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCANNER = ROOT / "scripts" / "leak_scan.py"
HOOK = ROOT / "scripts" / "hooks" / "pre-push"

HOME_LEAK = "/" + "home" + "/alice/projects/x"
DASH_LEAK = "-" + "home" + "-alice-projects-x"
LAN_IP = ".".join(["192", "168", "1", "5"])
CGNAT_IP = ".".join(["100", "64", "1", "2"])
SECRET = "Secret" + "Corp.example"


def git(repo: Path, *args: str, stdin: str | None = None) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return result.stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "commit.gpgsign", "false")
    commit(path, "README.md", "hello\n", "Initial commit")
    return path


def commit(
    repo: Path,
    name: str,
    content: str | bytes,
    message: str = "Change",
    email: str = "test@example.com",
) -> str:
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        target.write_bytes(content)
    else:
        target.write_text(content)
    git(repo, "add", "-A")
    git(repo, "-c", f"user.email={email}", "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture
def patterns(tmp_path: Path) -> Path:
    path = tmp_path / "patterns.txt"
    path.write_text(f"# private literals\n\n{SECRET}\n")
    return path


def scan(repo: Path, *revs: str, patterns: Path | None = None) -> subprocess.CompletedProcess:
    args = [sys.executable, str(SCANNER), "--repo", str(repo)]
    if patterns is not None:
        args += ["--patterns", str(patterns)]
    env = {**os.environ, "CGW_LEAK_PATTERNS": str(repo / "no-such-file")}
    return subprocess.run([*args, "--", *revs], capture_output=True, text=True, timeout=30, env=env)


def new_commits(repo: Path) -> tuple[str, ...]:
    """rev-list arguments for everything after the initial commit."""
    first = git(repo, "rev-list", "--max-parents=0", "HEAD").strip()
    return ("HEAD", "--not", first)


class TestGenericPatterns:
    def test_clean_commit_passes(self, repo):
        commit(repo, "a.py", "x = 1\n")
        result = scan(repo, *new_commits(repo))
        assert result.returncode == 0, result.stdout + result.stderr

    @pytest.mark.parametrize("leak", [HOME_LEAK, DASH_LEAK, LAN_IP, CGNAT_IP])
    def test_generic_leak_in_an_added_line_fails(self, repo, leak):
        commit(repo, "a.txt", f"path = {leak}\n")
        result = scan(repo, *new_commits(repo))
        assert result.returncode == 1
        assert "a.txt" in result.stdout

    @pytest.mark.parametrize(
        "fine",
        [
            "/home/user/projects/x",
            "-home-user-projects-x",
            "python 3.10.12.4 release",
            "10.5 seconds",
            "/homework/notes",
        ],
    )
    def test_placeholders_and_lookalikes_pass(self, repo, fine):
        commit(repo, "a.txt", f"value = {fine}\n")
        result = scan(repo, *new_commits(repo))
        assert result.returncode == 0, result.stdout

    def test_a_real_path_next_to_the_placeholder_still_fails(self, repo):
        commit(repo, "a.txt", f"/home/user/a and {HOME_LEAK}\n")
        assert scan(repo, *new_commits(repo)).returncode == 1

    def test_leak_in_a_file_path_fails(self, repo):
        commit(repo, f"fixtures{DASH_LEAK}/data.txt", "x\n")
        assert scan(repo, *new_commits(repo)).returncode == 1

    def test_leak_in_a_commit_message_fails(self, repo):
        commit(repo, "a.txt", "x\n", message=f"Fix path {HOME_LEAK}")
        assert scan(repo, *new_commits(repo)).returncode == 1

    def test_removed_lines_are_not_scanned(self, repo):
        first = commit(repo, "a.txt", f"{LAN_IP}\n")
        commit(repo, "a.txt", "clean\n")
        assert scan(repo, "HEAD", "--not", first).returncode == 0

    def test_only_commits_in_the_range_are_scanned(self, repo):
        base = commit(repo, "a.txt", f"{HOME_LEAK}\n")
        commit(repo, "b.txt", "clean\n")
        assert scan(repo, "HEAD", "--not", base).returncode == 0

    def test_a_binary_file_cannot_be_scanned_and_fails(self, repo):
        commit(repo, "blob.bin", b"\x00\x01binary\x00")
        result = scan(repo, *new_commits(repo))
        assert result.returncode == 1
        assert "binary" in result.stdout.lower()


class TestPrivateLiterals:
    def test_literal_in_content_fails_case_insensitively(self, repo, patterns):
        commit(repo, "a.txt", f"contact {SECRET.lower()}\n")
        assert scan(repo, *new_commits(repo), patterns=patterns).returncode == 1

    def test_literal_in_author_email_fails(self, repo, patterns):
        commit(repo, "a.txt", "x\n", email=f"me@{SECRET}")
        assert scan(repo, *new_commits(repo), patterns=patterns).returncode == 1

    def test_literal_in_message_fails(self, repo, patterns):
        commit(repo, "a.txt", "x\n", message=f"Thanks to {SECRET}")
        assert scan(repo, *new_commits(repo), patterns=patterns).returncode == 1

    def test_without_the_patterns_file_the_literal_is_not_known(self, repo):
        commit(repo, "a.txt", f"contact {SECRET}\n")
        assert scan(repo, *new_commits(repo)).returncode == 0

    def test_comments_and_blank_lines_are_not_patterns(self, repo, patterns):
        commit(repo, "a.txt", "# private literals\n\n")
        assert scan(repo, *new_commits(repo), patterns=patterns).returncode == 0

    def test_patterns_file_from_the_environment(self, repo, patterns):
        commit(repo, "a.txt", f"{SECRET}\n")
        env = {**os.environ, "CGW_LEAK_PATTERNS": str(patterns)}
        result = subprocess.run(
            [sys.executable, str(SCANNER), "--repo", str(repo), "--", *new_commits(repo)],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        assert result.returncode == 1


class TestFailsClosed:
    def test_a_bad_revision_is_an_error_not_clean(self, repo):
        result = scan(repo, "no-such-branch")
        assert result.returncode == 2
        assert "could not run" in result.stderr

    def test_an_explicit_missing_patterns_file_is_an_error(self, repo, tmp_path):
        commit(repo, "a.txt", "x\n")
        result = scan(repo, *new_commits(repo), patterns=tmp_path / "missing.txt")
        assert result.returncode == 2
        assert "patterns file not found" in result.stderr

    def test_an_empty_range_is_clean(self, repo):
        assert scan(repo, "HEAD", "--not", "HEAD").returncode == 0


class TestPrePushHook:
    @pytest.fixture
    def pushed(self, repo, tmp_path):
        remote = tmp_path / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True, timeout=30)
        git(repo, "remote", "add", "origin", str(remote))
        git(repo, "push", "-q", "origin", "main")
        git(repo, "fetch", "-q", "origin")
        return repo

    def run_hook(self, repo, stdin):
        env = {**os.environ, "CGW_LEAK_PATTERNS": str(repo / "no-such-file")}
        return subprocess.run(
            ["bash", str(HOOK), "origin", "unused-url"],
            cwd=repo,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )

    def test_new_branch_with_a_leak_is_refused(self, pushed):
        git(pushed, "switch", "-q", "-c", "topic")
        sha = commit(pushed, "a.txt", f"{HOME_LEAK}\n")
        zero = "0" * 40
        result = self.run_hook(pushed, f"refs/heads/topic {sha} refs/heads/topic {zero}\n")
        assert result.returncode == 1, result.stderr
        assert "finding" in result.stdout

    def test_new_branch_scans_only_commits_the_remote_lacks(self, pushed):
        git(pushed, "switch", "-q", "-c", "topic")
        sha = commit(pushed, "a.txt", "clean\n")
        zero = "0" * 40
        result = self.run_hook(pushed, f"refs/heads/topic {sha} refs/heads/topic {zero}\n")
        assert result.returncode == 0, result.stdout + result.stderr

    def test_update_scans_from_the_remote_sha(self, pushed):
        old = git(pushed, "rev-parse", "HEAD").strip()
        sha = commit(pushed, "a.txt", f"{LAN_IP}\n")
        result = self.run_hook(pushed, f"refs/heads/main {sha} refs/heads/main {old}\n")
        assert result.returncode == 1, result.stderr
        assert "finding" in result.stdout

    def test_a_branch_deletion_is_allowed(self, pushed):
        zero = "0" * 40
        old = git(pushed, "rev-parse", "HEAD").strip()
        result = self.run_hook(pushed, f"(delete) {zero} refs/heads/gone {old}\n")
        assert result.returncode == 0
