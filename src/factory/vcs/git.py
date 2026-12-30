"""Thin subprocess wrapper around the git CLI."""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

IDENTITY = {"GIT_AUTHOR_NAME": "Software Factory", "GIT_AUTHOR_EMAIL": "factory@localhost",
            "GIT_COMMITTER_NAME": "Software Factory", "GIT_COMMITTER_EMAIL": "factory@localhost"}


# Settings that would let repository content run programs on the host are switched off for every
# command. Command-line config outranks any repo config, including one planted by sandboxed code.
HARDENING = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
             "-c", "submodule.recurse=false", "-c", "diff.ignoreSubmodules=all",
             # the factory commits as itself: the operator's own key must neither sign that nor be needed for it
             "-c", "commit.gpgSign=false", "-c", "tag.gpgSign=false", "-c", "push.gpgSign=false")

# Variables that would redirect git to another repository; set only on purpose, never inherited.
_REPO_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")


class GitError(RuntimeError):
    def __init__(self, args, code, out):
        super().__init__(f"git {' '.join(map(str, args))} failed ({code}): {out.strip()}")
        self.code, self.out = code, out


def _env(extra: dict | None = None) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in _REPO_ENV}
    return {**env, **IDENTITY, "GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true", **(extra or {})}


def _text(raw: bytes) -> str:
    """Decode output without touching line endings: text mode would turn a lone CR inside a file into a line break.
    Bytes that are not UTF-8 become U+FFFD instead of an error."""
    return raw.decode("utf-8", "replace")


def git(*args, cwd: str | Path | None = None, check: bool = True, input: str | None = None,
        env: dict | None = None) -> str:
    p = subprocess.run(["git", *HARDENING, *map(str, args)], cwd=cwd, env=_env(env),
                       input=None if input is None else input.encode(), capture_output=True)
    out, err = _text(p.stdout), _text(p.stderr)
    if check and p.returncode != 0:
        raise GitError(args, p.returncode, err + out)
    return out if check else out + err


def git_ok(*args, cwd=None) -> bool:
    return subprocess.run(["git", *HARDENING, *map(str, args)], cwd=cwd, env=_env(),
                          capture_output=True).returncode == 0


def init_bare(path: str | Path) -> None:
    Path(path).mkdir(parents=True, exist_ok=True)
    git("init", "--bare", "-b", "main", str(path))


def resolve_commit(url: str, rev: str) -> str:
    """The full sha of a commit, branch or tag as it is in the repo at `url` now. Releases are named after it: one
    named after a branch would be found again later and rebuilt from the old commit."""
    with tempfile.TemporaryDirectory(prefix="factory-resolve-") as d:
        git("clone", "-q", "--bare", url, d)
        for name in (f"refs/heads/{rev}^{{commit}}", f"{rev}^{{commit}}"):
            if git_ok("rev-parse", "-q", "--verify", name, cwd=d):
                return git("rev-parse", "--verify", name, cwd=d).strip()
    raise GitError(("rev-parse", rev), 1, f"no commit, branch or tag {rev!r} in {url}")
