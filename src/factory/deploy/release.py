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
import os
import subprocess
import time
from pathlib import Path

from ..core.config import DeployConfig
from ..vcs.git import git

HEARTBEAT_STALE = 10.0     # seconds without a heartbeat before the supervisor counts as offline
RECENT = 600.0             # how long a finished deploy's outcome stays on the banner
ACTIVE = ("queued", "building", "restarting")
ACTIONS = ("deploy", "restart")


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
def build_release(cfg: DeployConfig, repo_url: str, sha: str, releases: Path) -> Path:
    """Check out `sha` into releases/<sha>/ and run the build and smoke commands. Raises on failure."""
    dest = releases / sha[:12]
    if not dest.exists():
        releases.mkdir(parents=True, exist_ok=True)
        git("clone", "-q", repo_url, str(dest))
    git("checkout", "-q", sha, cwd=dest)
    for label, cmd in (("build", cfg.build_cmd), ("smoke", cfg.smoke_cmd)):
        if not cmd:
            continue
        p = subprocess.run(cmd, shell=True, cwd=dest, capture_output=True, text=True)
        if p.returncode != 0:
            raise RuntimeError(f"release {label} failed:\n{(p.stdout + p.stderr)[-2000:]}")
    return dest


def write_status(data_dir: Path, status: dict) -> None:
    _write_json(_dir(data_dir) / "status.json", status)
