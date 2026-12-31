"""Release building and the channels between the server and the supervisor. PROTECTED PATH.

Server -> supervisor: `data/deploy/request.json`, one pending request at a time.
    {"action": "deploy" | "restart", "sha": ..., "by": ..., "time": ...}
`sha` is always present, so a supervisor that predates `action` still does something sensible (it deploys that sha).

Supervisor -> server: `data/deploy/status.json`, rewritten on every state change and every couple of seconds as a
heartbeat, so the server can tell whether a supervisor is running at all.
    {"state": ..., "action": "deploy" | "restart" | "", "sha": ..., "message": ..., "updated": ..., "heartbeat": ...}
The message is fixed text written by the supervisor and never contains build output. The supervisor sets the state
to `queued` before it claims a request, so at every moment either the request file or the status shows the work.
A supervisor that predates the status file writes none and counts as offline, though it still deploys.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path

from ..core.config import DeployConfig
from ..vcs.git import GitError, git

log = logging.getLogger("factory.release")

HEARTBEAT_STALE = 10.0     # seconds without a heartbeat before the supervisor counts as offline
RECENT = 600.0             # how long a finished deploy's outcome stays on the banner
ACTIVE = ("queued", "building", "restarting")
ACTIONS = ("deploy", "restart")
PRUNE_MIN_AGE = 3600.0     # a release touched this recently may still be building, so it is never pruned
WAIT_POLL = 1.0            # seconds between calls of `while_waiting` during a build
OUTPUT_KEEP = 20_000       # bytes read back from the end of a build's output
_RELEASE_NAME = re.compile(r"[0-9a-f]{7,12}\Z")


def _dir(data_dir: Path) -> Path:
    return Path(data_dir) / "deploy"


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


# ---- server side
def read_request(data_dir: Path) -> dict | None:
    try:
        r = json.loads((_dir(data_dir) / "request.json").read_text())
    except (OSError, ValueError):
        return None
    return r if isinstance(r, dict) else None


def request_deploy(data_dir: Path, sha: str, by: str = "") -> None:
    """Ask the supervisor to build and switch to `sha`. A newer deploy replaces a pending one (the latest merge
    wins) and also a pending restart, which a deploy includes."""
    _write_json(_dir(data_dir) / "request.json", {"action": "deploy", "sha": sha, "by": by, "time": time.time()})


def request_restart(data_dir: Path, release: str, by: str = "") -> bool:
    """Ask the supervisor to restart the running release. False if another request is already pending. The file is
    created with a hard link, which fails if one exists, so a deploy requested at the same moment is never replaced."""
    path = _dir(data_dir) / "request.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"request.{os.getpid()}.restart.tmp")
    tmp.write_text(json.dumps({"action": "restart", "sha": release, "by": by, "time": time.time()}))
    try:
        os.link(tmp, path)
    except FileExistsError:
        return False
    finally:
        tmp.unlink(missing_ok=True)
    return True


def read_status(data_dir: Path) -> dict:
    try:
        s = json.loads((_dir(data_dir) / "status.json").read_text())
    except (OSError, ValueError):
        return {}
    return s if isinstance(s, dict) else {}


def deploy_state(data_dir: Path, now: float | None = None) -> dict:
    """What the UI shows about deploys: whether a supervisor is running, and what it is doing or just did."""
    now = time.time() if now is None else now
    st, req = read_status(data_dir), read_request(data_dir)
    beat = st.get("heartbeat")
    online = isinstance(beat, (int, float)) and now - beat < HEARTBEAT_STALE
    state, sha, message = str(st.get("state", "idle")), str(st.get("sha", "")), str(st.get("message", ""))
    action = str(st.get("action", ""))
    updated = st.get("updated") if isinstance(st.get("updated"), (int, float)) else 0
    pending = (_dir(data_dir) / "request.json").exists()
    if pending:
        state, sha, action = "queued", str((req or {}).get("sha", "")), str((req or {}).get("action", "deploy"))
        message = ("Waiting for the supervisor to pick this up." if online else
                   "No supervisor has reported status. Start one with `factory supervise`; one started before deploy "
                   "status existed may still deploy this, but must be restarted by hand to report progress.")
        t = (req or {}).get("time")
        updated = t if isinstance(t, (int, float)) else now
    # Without a live supervisor nothing is in progress, whatever the files say: the UI warns but does not wait.
    active = state in ACTIVE and online
    return {"online": online, "state": state, "sha": sha[:12], "message": message, "updated": updated,
            "active": active, "recent": bool(updated) and now - updated < RECENT, "action": action}


# ---- supervisor side
def build_release(cfg: DeployConfig, repo_url: str, sha: str, releases: Path, hold=nullcontext,
                  while_waiting=None) -> Path:
    """Check out `sha` into releases/<sha>/ and run the build and smoke commands. Raises on failure, or when one of
    them runs longer than `cfg.build_timeout`. `hold` is a context manager that holds back a stop signal (see
    Supervisor._hold); `while_waiting` is called about once a second while the clone and the commands run."""
    dest = releases / sha[:12]
    if not dest.exists():
        releases.mkdir(parents=True, exist_ok=True)
        tmp = releases / f".{sha[:12]}.tmp"  # renamed when complete: an interrupted clone must not look like a release
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            git("clone", "-q", repo_url, str(tmp), while_waiting=while_waiting)
            os.rename(tmp, dest)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    os.utime(dest)  # prune_releases goes by this time
    git("checkout", "-q", sha, cwd=dest)
    for label, cmd in (("build", cfg.build_cmd), ("smoke", cfg.smoke_cmd)):
        if not cmd:
            continue
        code, out = _run(cmd, dest, hold, cfg.build_timeout, while_waiting)
        if code is None:
            raise RuntimeError(f"release {label} did not finish within {cfg.build_timeout:g}s:\n{out[-2000:]}")
        if code != 0:
            raise RuntimeError(f"release {label} failed:\n{out[-2000:]}")
    os.utime(dest)
    return dest


def _run(cmd: str, cwd: Path, hold, timeout: float, while_waiting=None) -> tuple[int | None, str]:
    """Run a shell command in a process group of its own, so that everything it started is stopped if we are, or if it
    is not done after `timeout` seconds (the exit code is then None). The output goes to a file: a process that the
    command leaves behind cannot keep us waiting by holding a pipe open."""
    p = None
    with tempfile.TemporaryFile() as output:
        try:
            with hold():
                p = subprocess.Popen(cmd, shell=True, cwd=cwd, stdout=output, stderr=subprocess.STDOUT,
                                     start_new_session=True)
            deadline, code = time.monotonic() + timeout, None
            while code is None and (left := deadline - time.monotonic()) > 0:
                try:
                    code = p.wait(min(left, WAIT_POLL))
                except subprocess.TimeoutExpired:
                    if while_waiting:
                        while_waiting()
            if code is None:
                stop_process(p, 5)
        except BaseException:
            if p:
                stop_process(p, 5)
            raise
        output.seek(max(0, output.seek(0, os.SEEK_END) - OUTPUT_KEEP))
        return code, output.read().decode(errors="replace")


def stop_process(p: subprocess.Popen, grace: float) -> None:
    """Stop `p`, the leader of its own process group, and whatever it leaves behind. Only the leader gets the first
    SIGTERM, so a server can finish with its own children (a git push, say) before they are stopped."""
    p.terminate()
    try:
        p.wait(grace)
    except subprocess.TimeoutExpired:
        log.warning("process %s did not stop within %ss", p.pid, grace)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if not _signal_group(p, sig):
            return
        deadline = time.time() + 5
        while time.time() < deadline:
            if not _signal_group(p, 0):
                return
            time.sleep(0.05)


def _signal_group(p: subprocess.Popen, sig: int) -> bool:
    """False if nothing is left in the group."""
    p.poll()  # a dead leader that nobody waited for still counts as a member
    try:
        os.killpg(p.pid, sig)
    except OSError:
        return False
    return True


def prune_releases(releases: Path, keep: int, protect: list[Path]) -> list[str]:
    """Delete all but the `keep` newest releases (0 keeps everything). Only an untouched checkout made by
    build_release is deleted, and never one in `protect`, the one `current` points at, or one that may be building."""
    if keep <= 0:
        return []
    for old in releases.glob(".*.old"):  # left by a prune that was interrupted
        shutil.rmtree(old, ignore_errors=True)
    protected = {p.resolve() for p in (*protect, releases / "current")}
    found = [d for d in releases.iterdir() if _RELEASE_NAME.match(d.name) and not d.is_symlink()
             and (d / ".git").is_dir()]
    removed = []
    for d in sorted(found, key=lambda d: d.stat().st_mtime, reverse=True)[keep:]:
        if d.resolve() in protected or time.time() - d.stat().st_mtime < PRUNE_MIN_AGE:
            continue
        try:
            ours = git("rev-parse", "HEAD", cwd=d).startswith(d.name) and not git("status", "--porcelain", cwd=d).strip()
            if not ours or any((d / n).exists() for n in ("data", "factory.toml")):  # ignored by git, but not ours
                log.warning("not pruning %s: it holds files or commits that the build did not make", d)
                continue
            old = d.with_name(f".{d.name}.old")  # renamed first: half a release must not look like a whole one
            os.rename(d, old)
            shutil.rmtree(old)
        except (GitError, OSError) as e:
            log.warning("cannot prune %s: %s", d, e)
            continue
        removed.append(d.name)
    return removed


def write_status(data_dir: Path, status: dict) -> None:
    _write_json(_dir(data_dir) / "status.json", status)
