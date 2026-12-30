"""The contributor git hooks, tested with real commits and real pushes.

Each test installs the hooks into its own throwaway repository and pushes to a local bare one.
Planted values are made at run time, so none is ever committed here.
"""

from __future__ import annotations

import os
import random
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ("pre-commit", "pre-push")
# pre-push as first published, before it scanned anything.
FIRST_PRE_PUSH = """\
#!/bin/bash
# Pre-push hook: refuse a push whose DESTINATION is main. Never bypass it: open a pull request.
#
# git hands this hook one line per ref on stdin: `<local ref> <local sha> <remote ref> <remote sha>`.
# The remote ref is the destination, so that is what is tested, not the branch you are standing on.

set -uo pipefail

protected="refs/heads/main"
blocked=""

while read -r _local_ref _local_sha remote_ref _remote_sha; do
    [ -z "${remote_ref:-}" ] && continue
    if [ "$remote_ref" = "$protected" ]; then
        blocked="$remote_ref"
    fi
done

if [ -n "$blocked" ]; then
    echo ""
    echo "  This push targets ${blocked#refs/heads/}, a protected branch. Open a pull request instead."
    echo ""
    exit 1
fi

exit 0
"""  # noqa: E501

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the hooks are bash scripts")


def planted() -> str:
    """A line with a number shaped like a Danish personal number."""
    return f"id: 010190-{random.randrange(10000):04d}\n"  # noqa: S311


class Repo:
    """A clone holding this folder's hook scripts, and the bare repository it pushes to."""

    def __init__(self, tmp: Path) -> None:
        self.path = tmp / "clone"
        self.bare = tmp / "remote.git"
        self.hooks = self.path / ".git" / "hooks"
        # No setting of the machine's own git, and none of a git hook that runs these tests.
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        for who in ("AUTHOR", "COMMITTER"):
            self.env |= {f"GIT_{who}_NAME": "t", f"GIT_{who}_EMAIL": "t@example.invalid"}
        subprocess.run(
            ["git", "init", "-q", "--bare", str(self.bare)], check=True, env=self.env, cwd=tmp
        )
        subprocess.run(["git", "init", "-q", str(self.path)], check=True, env=self.env, cwd=tmp)
        self.git("checkout", "-q", "-b", "main")
        shutil.copytree(ROOT / ".hooks", self.path / ".hooks")
        shutil.copytree(ROOT / ".github" / "scripts", self.path / ".github" / "scripts")
        self.git("add", "-f", ".hooks", ".github")
        self.git("commit", "-q", "-m", "start")
        self.git("remote", "add", "origin", str(self.bare))
        self.git("push", "-q", "origin", "main")

    def run(self, *cmd: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(cmd, cwd=self.path, env=self.env, capture_output=True, text=True)

    def git(self, *args: str) -> str:
        done = self.run("git", *args)
        assert done.returncode == 0, f"git {args}: {done.stdout}{done.stderr}"
        return done.stdout.strip()

    def install(self) -> subprocess.CompletedProcess[str]:
        return self.run("bash", ".hooks/install.sh")

    def commit(self, name: str, text: str | None) -> str:
        """Commit a file (None deletes it) past the pre-commit hook, which is not under test."""
        if text is None:
            self.git("rm", "-q", name)
        else:
            (self.path / name).write_text(text, encoding="utf-8")
            self.git("add", "-f", name)
        self.git("commit", "-q", "--no-verify", "-m", name)
        return self.git("rev-parse", "HEAD")

    def branch(self, name: str, start: str = "main") -> None:
        self.git("checkout", "-q", "-b", name, start)

    def push(self, *args: str) -> subprocess.CompletedProcess[str]:
        return self.run("git", "push", *args)

    def remote_refs(self) -> dict[str, str]:
        lines = self.git("ls-remote", str(self.bare)).splitlines()
        return {ref: sha for sha, ref in (line.split("\t") for line in lines)}


@pytest.fixture
def bare_install(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


@pytest.fixture
def repo(bare_install: Repo) -> Repo:
    done = bare_install.install()
    assert done.returncode == 0, done.stdout + done.stderr
    return bare_install


def refused(repo: Repo, *args: str) -> str:
    before = repo.remote_refs()
    done = repo.push(*args)
    assert done.returncode != 0, "the push was allowed"
    assert repo.remote_refs() == before
    return done.stdout + done.stderr


def allowed(repo: Repo, *args: str) -> None:
    done = repo.push(*args)
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize("hook", HOOKS)
def test_install_keeps_a_foreign_hook_and_installs_neither(bare_install: Repo, hook: str) -> None:
    mine = b"#!/bin/sh\necho mine\n"
    (bare_install.hooks / hook).write_bytes(mine)
    done = bare_install.install()
    assert done.returncode == 1
    assert "different git hook" in done.stdout and hook in done.stdout
    assert (bare_install.hooks / hook).read_bytes() == mine
    other = HOOKS[1 - HOOKS.index(hook)]
    assert not (bare_install.hooks / other).exists()


def test_install_never_writes_through_a_symlink(bare_install: Repo, tmp_path: Path) -> None:
    target = tmp_path / "shared-hook"
    target.write_text(FIRST_PRE_PUSH, encoding="utf-8")
    (bare_install.hooks / "pre-push").symlink_to(target)
    assert bare_install.install().returncode == 1
    assert target.read_text(encoding="utf-8") == FIRST_PRE_PUSH


def test_install_updates_the_hooks_it_installed_before(bare_install: Repo) -> None:
    shutil.copy(ROOT / ".hooks" / "pre-commit", bare_install.hooks / "pre-commit")
    (bare_install.hooks / "pre-push").write_text(FIRST_PRE_PUSH, encoding="utf-8")
    for _ in range(2):  # the second run finds today's own hooks
        done = bare_install.install()
        assert done.returncode == 0, done.stdout + done.stderr
        for hook in HOOKS:
            installed = (bare_install.hooks / hook).read_bytes()
            assert installed == (ROOT / ".hooks" / hook).read_bytes()


@pytest.mark.parametrize("hook", HOOKS)
def test_every_shipped_hook_is_listed(bare_install: Repo, hook: str) -> None:
    # Without its line, the next version of install.sh would refuse to update this one.
    blob = bare_install.git("hash-object", "--no-filters", str(ROOT / ".hooks" / hook))
    listed = (ROOT / ".hooks" / "installed-ids").read_text(encoding="utf-8").splitlines()
    assert f"{hook} {blob}" in listed


def test_install_probe_leaves_the_work_tree_alone(bare_install: Repo) -> None:
    mine = bare_install.path / ".__hookprobe__.edf"
    mine.write_bytes(b"my recording")
    before = bare_install.git("status", "--porcelain", "--ignored")
    done = bare_install.install()
    assert done.returncode == 0, done.stdout + done.stderr
    assert mine.read_bytes() == b"my recording"
    assert bare_install.git("status", "--porcelain", "--ignored") == before


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("exit 0\n", "refuses an added .edf     : 0"),
        ("exit 1\n", "allows feature destination: 0"),
    ],
)
def test_install_fails_when_the_push_scan_is_dead(
    bare_install: Repo, body: str, message: str
) -> None:
    (bare_install.path / ".github" / "scripts" / "scan-guard.sh").write_text(body, encoding="utf-8")
    done = bare_install.install()
    assert done.returncode == 1
    assert message in done.stdout


def test_commit_of_a_finding_beside_a_nul_byte_is_refused(repo: Repo) -> None:
    head = repo.git("rev-parse", "HEAD")
    (repo.path / "notes.txt").write_bytes(b"a\0b\n" + planted().encode())
    repo.git("add", "notes.txt")
    done = repo.run("git", "commit", "-m", "notes")
    assert done.returncode != 0
    assert "notes.txt:2" in done.stdout + done.stderr
    assert repo.git("rev-parse", "HEAD") == head


def test_push_of_a_clean_branch_a_second_push_and_a_deletion(repo: Repo) -> None:
    repo.branch("work")
    repo.commit("a.txt", "a\n")
    allowed(repo, "origin", "work")
    second = repo.commit("b.txt", "b\n")
    allowed(repo, "origin", "work")
    assert repo.remote_refs()["refs/heads/work"] == second
    allowed(repo, "origin", "--delete", "work")
    assert "refs/heads/work" not in repo.remote_refs()


def test_push_with_nothing_new_is_allowed(repo: Repo) -> None:
    repo.git("tag", "light")
    repo.git("tag", "-a", "annotated", "-m", "v")
    allowed(repo, "origin", "light", "annotated", "main:refs/heads/same")


def test_push_of_a_clean_branch_to_a_plain_url(repo: Repo) -> None:
    repo.git("remote", "remove", "origin")
    repo.branch("work")
    repo.commit("a.txt", "a\n")
    allowed(repo, str(repo.bare), "work")


def test_push_to_main_is_refused(repo: Repo) -> None:
    repo.branch("work")
    repo.commit("a.txt", "a\n")
    assert "protected branch" in refused(repo, "origin", "work:main")


@pytest.mark.parametrize("remote", ["origin", "url"])
def test_push_of_a_value_added_then_deleted_is_refused(repo: Repo, remote: str) -> None:
    repo.branch("work")
    repo.commit("a.txt", planted())
    repo.commit("a.txt", None)
    assert "a.txt:1" in refused(repo, str(repo.bare) if remote == "url" else remote, "work")


def test_second_push_is_scanned_too(repo: Repo) -> None:
    repo.branch("work")
    repo.commit("a.txt", "a\n")
    allowed(repo, "origin", "work")
    repo.commit("b.txt", planted())
    assert "b.txt:1" in refused(repo, "origin", "work")


def test_push_of_a_value_only_in_a_merge_commit_is_refused(repo: Repo) -> None:
    repo.branch("side")
    repo.commit("side.txt", "s\n")
    repo.branch("work")
    repo.commit("work.txt", "w\n")
    repo.git("merge", "-q", "--no-ff", "--no-commit", "side")
    repo.commit("a.txt", planted())
    assert "a.txt:1" in refused(repo, "origin", "work")


def test_every_pushed_ref_is_scanned(repo: Repo) -> None:
    repo.branch("clean")
    repo.commit("a.txt", "a\n")
    repo.branch("dirty")
    repo.commit("b.txt", planted())
    repo.git("tag", "-a", "v1", "-m", "v")
    assert "b.txt:1" in refused(repo, "origin", "clean", "v1")


def test_tracking_branches_do_not_count_as_published(repo: Repo) -> None:
    # Fetch from one repository, push to another: origin/work says nothing about the second.
    repo.branch("work")
    repo.commit("a.txt", planted())
    repo.git("update-ref", "refs/remotes/origin/work", "HEAD")
    repo.commit("b.txt", "b\n")
    assert "a.txt:1" in refused(repo, "origin", "work")


def test_push_is_refused_when_the_history_is_unrelated(repo: Repo) -> None:
    repo.git("checkout", "-q", "--orphan", "island")
    repo.git("commit", "-q", "--no-verify", "-m", "island")
    assert "the commits to scan are unknown" in refused(repo, "origin", "island")


def test_push_is_refused_when_the_object_is_not_a_commit(repo: Repo) -> None:
    repo.git("tag", "blob", "HEAD:.hooks/pre-push")
    assert "is not a commit" in refused(repo, "origin", "blob")


def test_push_is_refused_when_the_remote_cannot_be_listed(repo: Repo) -> None:
    head = repo.commit("a.txt", "a\n")
    line = f"refs/heads/x {head} refs/heads/x {'0' * 40}\n"
    done = subprocess.run(
        [str(repo.hooks / "pre-push"), "gone", str(repo.path / "gone.git")],
        input=line,
        cwd=repo.path,
        env=repo.env,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 1
    assert "could not list what the remote already has" in done.stderr


def test_push_is_refused_from_a_branch_without_the_scan(repo: Repo) -> None:
    repo.branch("old")
    repo.git("rm", "-q", "-r", ".github")
    repo.git("commit", "-q", "--no-verify", "-m", "old")
    assert "no guard scripts" in refused(repo, "origin", "old")


def test_ci_blocks_the_same_file_types_as_the_guard() -> None:
    guard = (ROOT / ".hooks" / "phi-guard.sh").read_text(encoding="utf-8")
    workflow = (ROOT / ".github" / "workflows" / "phi-guard.yml").read_text(encoding="utf-8")
    ours = re.findall(r"^\s*BIN_RE='([^']+)'$", guard, flags=re.MULTILINE)
    theirs = re.findall(r"^\s*bin=.* grep -iE '([^']+)'\)$", workflow, flags=re.MULTILINE)
    assert len(ours) == 1 and theirs == ours
