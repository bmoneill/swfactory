"""CodeRepo: a local clone of a target's code repo plus per-run worktrees.

Worktrees are mounted read-write into the sandbox, so after an agent has run, nothing in a worktree can be
trusted, including its `.git` entry. A sandboxed command could replace it with a repository of its own whose
config makes git run programs (core.fsmonitor, hooks). Every host-side git command on a worktree therefore
goes through `git_in`, which names the real git dir recorded when the worktree was created and never lets
git discover one from the worktree.
"""
from __future__ import annotations

import os
import re
import shutil
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path

from ..sandbox.base import SandboxError, confine
from .git import GitError, git


# What a human approves must be the whole change. These override host config and HARDENING's ignoreSubmodules, which
# would leave a moved submodule out. Comparing two commits never runs git inside a submodule.
DIFF_FLAGS = ("--ignore-submodules=none", "--submodule=short", "--no-ext-diff", "--no-textconv", "--no-color",
              "--src-prefix=a/", "--dst-prefix=b/")


class UnsafeWorktreeError(RuntimeError):
    """The worktree contains something the host refuses to hand to git (e.g. a nested repository)."""


# which index stages an unmerged path has -> what happened (1: merge base, 2: this branch, 3: main)
_CONFLICTS = {"123": "changed on both sides", "23": "added on both sides", "12": "deleted on main, changed here",
              "13": "deleted here, changed on main"}
_MARKER = re.compile(rb"^(<{7,}|>{7,}) ", re.M)


class CodeRepo:
    def __init__(self, path: Path, remote: str, main: str, work_dir: Path):
        self.path, self.remote, self.main, self.work_dir = Path(path), remote, main, Path(work_dir)
        self._lock = threading.RLock()
        self._gitdirs: dict[Path, Path] = {}

    def ensure(self) -> None:
        with self._lock:
            if not (self.path / ".git").exists():
                self.path.parent.mkdir(parents=True, exist_ok=True)
                git("clone", "-q", self.remote, str(self.path))
            git("config", "user.name", "Software Factory", cwd=self.path)
            git("config", "user.email", "factory@localhost", cwd=self.path)
            # outranks every .gitattributes in the repo, where `-diff` would reduce a file to "Binary files differ"
            info = self.path / ".git" / "info"
            info.mkdir(exist_ok=True)
            (info / "attributes").write_text("* !diff\n")
            self.work_dir.mkdir(parents=True, exist_ok=True)

    def sync(self) -> None:
        with self._lock:
            self.ensure()
            git("fetch", "-q", "--prune", "origin", cwd=self.path)

    def rev(self, ref: str) -> str | None:
        r = git("rev-parse", "--verify", "-q", ref + "^{commit}", cwd=self.path, check=False).strip()
        return r if len(r) == 40 else None

    def remote_head(self, branch: str) -> str | None:
        return self.rev(f"refs/remotes/origin/{branch}")

    @property
    def main_ref(self) -> str:
        return f"origin/{self.main}"

    # ---- worktrees
    def _reap_stale(self, branch: str) -> None:
        """Remove worktrees of `branch` that no live run in this process owns. A killed or crashed factory never
        ran the cleanup below, and git refuses to check a branch out in two worktrees. Caller holds the lock."""
        listing = git("worktree", "list", "--porcelain", cwd=self.path, check=False)
        for block in listing.split("\n\n"):
            fields = dict(line.split(" ", 1) for line in block.splitlines() if " " in line)
            if fields.get("branch") != f"refs/heads/{branch}" or "worktree" not in fields:
                continue
            stale = Path(fields["worktree"]).resolve()
            if stale in self._gitdirs or stale == self.path.resolve():
                continue
            shutil.rmtree(stale, ignore_errors=True)
            git("worktree", "prune", cwd=self.path, check=False)
            git("worktree", "remove", "--force", str(stale), cwd=self.path, check=False)

    def remove_leftover_worktrees(self) -> None:
        """Delete every worktree no live run in this process owns: a killed factory never ran the clean-up below. Only
        for the start of the one factory that uses `work_dir`."""
        with self._lock:
            for path in self.work_dir.iterdir():
                if path.is_dir() and not path.is_symlink() and path.resolve() not in self._gitdirs:
                    shutil.rmtree(path, ignore_errors=True)
            git("worktree", "prune", cwd=self.path, check=False)

    @contextmanager
    def worktree(self, branch: str | None = None, start: str | None = None):
        """Yield a fresh worktree path. With `branch`, creates/resets that local branch at `start`;
        without, checks out `start` detached (read-only use)."""
        start = start or self.main_ref
        path = (self.work_dir / uuid.uuid4().hex[:10]).resolve()
        with self._lock:
            if branch:
                self._reap_stale(branch)
                git("worktree", "add", "-q", "-B", branch, str(path), start, cwd=self.path)
            else:
                git("worktree", "add", "-q", "--detach", str(path), start, cwd=self.path)
            # read now, before anything else has touched the worktree
            gitdir = Path(git("rev-parse", "--absolute-git-dir", cwd=path).strip())
            self._gitdirs[path] = gitdir
        try:
            yield path
        finally:
            with self._lock:
                self._gitdirs.pop(path, None)
                # delete the files first: `git worktree remove` would open the worktree's own `.git`
                shutil.rmtree(path, ignore_errors=True)
                git("worktree", "prune", cwd=self.path, check=False)
                if path.exists():
                    git("worktree", "remove", "--force", str(path), cwd=self.path, check=False)
                if branch:
                    git("branch", "-D", branch, cwd=self.path, check=False)

    def git_in(self, wt: Path, *args, check: bool = True) -> str:
        """Run git on a worktree this repo created, using its recorded git dir (never the worktree's `.git`)."""
        wt = Path(wt).resolve()
        gitdir = self._gitdirs.get(wt)
        if gitdir is None:
            raise UnsafeWorktreeError(f"{wt} is not a live worktree of {self.path}")
        return git(*args, cwd=wt, check=check, env={"GIT_DIR": str(gitdir), "GIT_WORK_TREE": str(wt)})

    @staticmethod
    def nested_repos(wt: Path) -> list[str]:
        """Paths of `.git` entries below the worktree root (the root's own `.git` is ignored by git_in)."""
        wt = Path(wt)
        found = []
        for dirpath, dirnames, filenames in os.walk(wt):  # does not follow symlinks
            rel = Path(dirpath).relative_to(wt)
            if rel == Path("."):
                dirnames[:] = [d for d in dirnames if d != ".git"]
                continue
            for name in (*dirnames, *filenames):
                if name.lower() == ".git":
                    found.append(str(rel / name))
            dirnames[:] = [d for d in dirnames if d.lower() != ".git"]
        return sorted(found)

    def commit_all(self, wt: Path, message: str) -> bool:
        nested = self.nested_repos(wt)
        if nested:
            raise UnsafeWorktreeError("refusing to commit: the workspace contains nested git repositories: "
                                      + ", ".join(nested))
        self.git_in(wt, "add", "-A")
        # a merge left open by merge_main is concluded even if its resolution equals what the branch already had
        merging = self.git_in(wt, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).strip()
        if not merging and not self.git_in(wt, "status", "--porcelain").strip():
            return False
        self.git_in(wt, "commit", "-q", "-m", message)
        return True

    def merge_main(self, wt: Path) -> dict[str, str]:
        """Merge current main into the worktree's branch. Returns {} if that worked, else the conflicted paths and
        what happened to each. The merge then stays open, with conflict markers in the files, until `commit_all`."""
        try:
            self.git_in(wt, "merge", "-q", "--ff", "--no-edit", self.main_ref)
        except GitError:
            stages: dict[str, str] = {}
            for entry in self.git_in(wt, "ls-files", "-u", "-z").split("\0"):
                info, _, path = entry.partition("\t")
                if path:
                    stages[path] = stages.get(path, "") + info.split()[2]
            if not stages:  # it failed for another reason
                raise
            return {p: _CONFLICTS.get(s, "renamed differently on each side") for p, s in stages.items()}
        return {}

    def unresolved(self, wt: Path, paths) -> list[str]:
        """Which of `paths` still contain conflict markers."""
        found = []
        for rel in paths:
            try:
                p = confine(wt, rel)
            except SandboxError:
                continue
            if p.is_file() and _MARKER.search(p.read_bytes()):
                found.append(rel)
        return found

    def clean_untracked(self, wt: Path) -> None:
        """Remove files that are neither committed nor ignored, and undo changes to committed ones: build and test
        output, after a verification run (everything the agent wrote was committed first). Keeps it from being swept
        into the next commit, where it would pass for the agent's work."""
        self.git_in(wt, "reset", "-q", "--hard")
        self.git_in(wt, "clean", "-fdq")

    def head(self, wt: Path) -> str:
        return self.git_in(wt, "rev-parse", "HEAD").strip()

    def ahead_count(self, wt: Path) -> int:
        return int(self.git_in(wt, "rev-list", "--count", f"{self.main_ref}..HEAD").strip() or 0)

    def push(self, wt: Path, branch: str) -> None:
        self.git_in(wt, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")

    def agent_heads(self) -> dict[str, str]:
        """The agent/* branches on the remote and their heads, as of the last fetch or push."""
        out = git("for-each-ref", "--format=%(objectname) %(refname:lstrip=3)", "refs/remotes/origin/agent/",
                  cwd=self.path)
        return {b: sha for sha, b in (line.split(" ", 1) for line in out.splitlines())}

    def delete_branch(self, branch: str, sha: str) -> None:
        """Delete an agent branch on the remote, only if its head there is still `sha`."""
        if not branch.startswith("agent/") or branch == self.main:
            raise ValueError(f"not an agent branch: {branch}")
        with self._lock:
            git("push", "-q", f"--force-with-lease=refs/heads/{branch}:{sha}", "origin", f":refs/heads/{branch}",
                cwd=self.path)

    def diff(self, branch: str) -> str:
        return git("diff", *DIFF_FLAGS, f"{self.main_ref}...origin/{branch}", cwd=self.path)

    def changed_files(self, branch: str) -> list[str]:
        """Every path the branch touches. A rename counts as both its old and its new path."""
        out = git("diff", *DIFF_FLAGS, "--name-only", "--no-renames", "-z", f"{self.main_ref}...origin/{branch}",
                  cwd=self.path)
        return [p for p in out.split("\0") if p]

    def tracked_files(self, wt: Path) -> list[str]:
        return [l for l in self.git_in(wt, "ls-files").splitlines() if l]
