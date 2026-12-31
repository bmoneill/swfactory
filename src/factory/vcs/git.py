"""Thin subprocess wrapper around the git CLI."""
from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable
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

# Seconds before a git command is given up on. A remote that stops answering would otherwise be waited for without end,
# and the orchestrator contacts the remotes one after another.
TIMEOUT = 600.0
TIMEOUTS = {"ls-remote": 60.0, "fetch": 300.0, "pull": 300.0, "push": 300.0, "clone": 1800.0}
WAIT_POLL = 1.0
KILL_GRACE = 5.0  # seconds git gets to clean up after itself before it is killed outright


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


def _descendants(pid: int) -> list[int]:
    """`pid` and every process below it, parents first."""
    if os.path.exists("/proc/self/stat"):
        pairs = []
        for d in filter(str.isdecimal, os.listdir("/proc")):
            try:
                stat = Path(f"/proc/{d}/stat").read_text()
            except OSError:
                continue
            pairs.append((int(d), int(stat.rpartition(")")[2].split()[1])))
    else:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True).stdout
        pairs = [tuple(map(int, line.split())) for line in out.splitlines()]
    found = [pid]
    for parent in found:  # grows while it is walked
        found += [child for child, of in pairs if of == parent]
    return found


def _kill_tree(p: subprocess.Popen) -> None:
    """Kill git and what it started (ssh, git-remote-https), which would otherwise go on waiting for the remote. Not by
    process group: git stays in the server's, so that stopping the server stops it too."""
    try:
        pids = _descendants(p.pid)  # collected first: once git is gone they no longer show as its descendants
    except (OSError, ValueError):
        pids = [p.pid]
    p.terminate()  # lets a clone remove what it has made, which would otherwise pass for a finished one
    try:
        p.wait(KILL_GRACE)
    except subprocess.TimeoutExpired:
        pass
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    p.wait()


def _run(args, cwd, env: dict, input: str | None = None,
         while_waiting: Callable[[], None] | None = None) -> tuple[int | None, str, str]:
    """(exit code, stdout, stderr); the code is None if git ran out of time. Input and output go through files, so
    nothing that git leaves running can keep this waiting by holding a pipe open."""
    timeout = TIMEOUTS.get(str(args[0]), TIMEOUT)
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err, tempfile.TemporaryFile() as stdin:
        if input is not None:
            stdin.write(input.encode())
            stdin.seek(0)
        p = subprocess.Popen(["git", *HARDENING, *map(str, args)], cwd=cwd, env=env,
                             stdin=None if input is None else stdin, stdout=out, stderr=err)
        deadline, code = time.monotonic() + timeout, None
        try:
            while code is None and (left := deadline - time.monotonic()) > 0:
                try:
                    code = p.wait(min(left, WAIT_POLL) if while_waiting else left)
                except subprocess.TimeoutExpired:
                    if while_waiting:
                        while_waiting()
        finally:
            if p.poll() is None:
                _kill_tree(p)
        out.seek(0)
        err.seek(0)
        errors = _text(err.read())
        if code is None:
            errors += f"\ngit {args[0]} timed out after {timeout:g}s"
        return code, _text(out.read()), errors


def git(*args, cwd: str | Path | None = None, check: bool = True, input: str | None = None,
        env: dict | None = None, while_waiting: Callable[[], None] | None = None) -> str:
    """Run git. With `check`, a failure or a timeout raises GitError; without, both show only in the returned text.
    `while_waiting` is called about once a second for as long as git runs."""
    code, out, err = _run(args, cwd, _env(env), input, while_waiting)
    if check and code != 0:
        raise GitError(args, 124 if code is None else code, err + out)
    return out if check else out + err


def git_ok(*args, cwd=None) -> bool:
    return _run(args, cwd, _env())[0] == 0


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
