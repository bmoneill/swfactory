"""Supervisor: small, rarely changed. PROTECTED PATH.

Runs the `current` release as a child process; on a deploy request it builds + smoke-tests the new release,
switches the symlink, restarts, polls /healthz, and rolls back automatically on failure. A restart request
restarts the running release. It reports what it is doing, and a heartbeat, in data/deploy/status.json."""
from __future__ import annotations

import json
import logging
import os
import shlex
import signal
import subprocess
import threading
import time
from pathlib import Path

import httpx

from ..core.config import Config
from ..vcs.git import git
from .release import ACTIONS, build_release, read_request, write_status

log = logging.getLogger("factory.supervisor")


class Supervisor:
    def __init__(self, cfg: Config, config_path: str):
        self.cfg = cfg
        # the server runs with cwd=current, a clone without the (gitignored) config file
        self.config_path = str(Path(config_path).resolve())
        self.releases = (Path(cfg.deploy.releases_dir) if Path(cfg.deploy.releases_dir).is_absolute()
                         else cfg.base_dir / cfg.deploy.releases_dir)
        self.current = self.releases / "current"
        self.request = cfg.data_dir / "deploy" / "request.json"
        self.child: subprocess.Popen | None = None
        self._state = {"state": "idle", "action": "", "sha": "", "message": "", "updated": 0.0}
        self._state_lock = threading.RLock()
        self._beat_stop = threading.Event()

    # ---- status for the server (state changes, plus a heartbeat so it can tell we are alive during long builds)
    def _release_name(self) -> str:
        return self.current.resolve().name if self.current.exists() else ""

    def _flush(self) -> None:
        with self._state_lock:
            try:
                write_status(self.cfg.data_dir, {**self._state, "heartbeat": time.time()})
            except OSError as e:
                log.warning("cannot write deploy status: %s", e)

    def _set(self, state: str, sha: str = "", message: str = "", action: str = "") -> None:
        with self._state_lock:
            self._state = {"state": state, "action": action, "sha": sha, "message": message, "updated": time.time()}
            self._flush()

    def _beat(self) -> None:
        while not self._beat_stop.wait(2.0):
            self._flush()

    # ---- child process
    def _start(self) -> None:
        env = {**os.environ, "FACTORY_RELEASE": os.path.realpath(self.current).rsplit("/", 1)[-1]}
        cmd = shlex.split(self.cfg.deploy.serve_cmd) + ["--config", self.config_path]
        self.child = subprocess.Popen(cmd, cwd=self.current, env=env)

    def _stop(self) -> None:
        if self.child and self.child.poll() is None:
            self.child.send_signal(signal.SIGTERM)
            try:
                self.child.wait(30)
            except subprocess.TimeoutExpired:
                self.child.kill()
        self.child = None

    def healthy(self) -> bool:
        deadline = time.time() + self.cfg.deploy.health_timeout
        while time.time() < deadline:
            if self.child and self.child.poll() is not None:
                return False
            try:
                if httpx.get(self.cfg.deploy.health_url, timeout=2).status_code == 200:
                    return True
            except httpx.HTTPError:
                pass
            time.sleep(1)
        return False

    def _point_current(self, release: Path) -> None:
        tmp = self.releases / ".current.tmp"
        tmp.unlink(missing_ok=True)
        tmp.symlink_to(release.resolve())
        os.replace(tmp, self.current)

    # ---- deploy with rollback
    def deploy(self, sha: str) -> bool:
        target = self.cfg.targets[self.cfg.factory_target]
        previous = self.current.resolve() if self.current.exists() else None
        self._set("building", sha[:12], "Building and testing the new release.", "deploy")
        try:
            new = build_release(self.cfg.deploy, target.code_repo, sha, self.releases)
        except Exception as e:  # the detail (build output) stays in this log, not in the status the UI shows
            log.error("build/smoke failed, keeping current release: %s", e)
            self._set("failed", sha[:12], "The build or smoke test failed; the running release is unchanged.", "deploy")
            return False
        self._set("restarting", sha[:12], "Restarting onto the new release.", "deploy")
        self._stop()
        self._point_current(new)
        self._start()
        if self.healthy():
            git("tag", "-f", "last-good", sha, cwd=new, check=False)
            git("push", "-q", "-f", "origin", "refs/tags/last-good", cwd=new, check=False)
            log.info("deployed %s", sha)
            self._set("healthy", sha[:12], "The new release is running.", "deploy")
            return True
        log.error("health check failed; rolling back")
        self._stop()
        if previous:
            self._point_current(previous)
            self._start()
        self._set("rolled_back", sha[:12], "The new release did not become healthy; the previous release was restored."
                  if previous else "The new release did not become healthy and there was no previous release.", "deploy")
        return False

    def restart(self) -> bool:
        """Restart the running release (a new process, same code)."""
        name = self._release_name()
        self._set("restarting", name, "Restarting the factory.", "restart")
        self._stop()
        self._start()
        if self.healthy():
            self._set("healthy", name, "The factory is back up.", "restart")
            return True
        log.error("restart: the server did not become healthy")
        self._set("failed", name, "The factory did not become healthy after restarting.", "restart")
        return False

    def handle_request(self) -> None:
        """Take the pending request, if any. It is claimed by an atomic rename, so a request that arrives while this
        one runs is kept for the next pass instead of being deleted with it. The status says `queued` before the
        claim, so the UI never sees a moment with neither a request nor a busy status."""
        if not self.request.exists():
            return
        early = _parse_request(read_request(self.cfg.data_dir))
        if early:
            self._set("queued", early[1][:12], "The supervisor is starting on this.", early[0])
        taken = self.request.with_name("request.taken")
        req = None
        try:
            os.replace(self.request, taken)
            req = json.loads(taken.read_text())
        except (OSError, ValueError) as e:
            log.error("ignoring unreadable deploy request: %s", type(e).__name__)
        finally:
            taken.unlink(missing_ok=True)
        parsed = _parse_request(req)
        if not parsed:
            if req is not None:
                log.error("ignoring deploy request without a sha or with an unknown action")
            if early:
                self._set("idle", self._release_name())
            return
        action, sha = parsed
        log.info("%s requested by %s", action, req.get("by") or "unknown")
        if action == "restart":
            self.restart()
        else:
            self.deploy(sha)

    def run(self) -> None:
        if not self.current.exists():
            raise SystemExit(f"no release at {self.current}; bootstrap one with `factory release <sha>`")
        self._start()
        self._set("idle", self._release_name())
        threading.Thread(target=self._beat, daemon=True, name="deploy-heartbeat").start()
        try:
            while True:
                time.sleep(2)
                if self.child and self.child.poll() is not None:
                    log.warning("server exited; restarting")
                    self._start()
                self.handle_request()
        finally:
            self._beat_stop.set()
            self._stop()


def _parse_request(req) -> tuple[str, str] | None:
    """(action, sha) from a request, or None if it is not one. A request without `action` (an older server) deploys."""
    if not isinstance(req, dict) or "sha" not in req:
        return None
    action = req.get("action", "deploy")
    return (action, str(req["sha"])) if action in ACTIONS else None
