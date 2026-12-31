"""Supervisor: small, rarely changed. PROTECTED PATH.

Runs the `current` release as a child process; on a deploy request it builds + smoke-tests the new release,
switches the symlink, restarts, polls /healthz, and rolls back automatically on failure. A restart request
restarts the running release. It reports what it is doing, and a heartbeat, in data/deploy/status.json.
SIGTERM, SIGINT and SIGHUP stop the server, and any build in progress, before the supervisor exits."""
from __future__ import annotations

import json
import logging
import os
import shlex
import signal
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpx

from ..core.config import Config
from ..vcs.git import git
from .release import (ACTIONS, ACTIVE, build_release, prune_releases, read_request, read_status, stop_process,
                      write_status)

log = logging.getLogger("factory.supervisor")

INTERRUPTED = "The supervisor was stopped before this finished; the current release is unchanged."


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
        self._stop_signal = 0
        self._held = False

    # ---- status for the server (state changes, plus a heartbeat so it can tell we are alive during long builds)
    def _release_name(self) -> str:
        return self.current.resolve().name if self.current.exists() else ""

    def _flush(self) -> None:
        """Write the status. Once we are stopping the heartbeat is 0, so the UI shows `offline` at once."""
        with self._state_lock:
            beat = 0.0 if self._beat_stop.is_set() else time.time()
            try:
                write_status(self.cfg.data_dir, {**self._state, "heartbeat": beat})
            except OSError as e:
                log.warning("cannot write deploy status: %s", e)

    def _set(self, state: str, sha: str = "", message: str = "", action: str = "") -> None:
        with self._state_lock:
            self._state = {"state": state, "action": action, "sha": sha, "message": message, "updated": time.time()}
            self._flush()

    def _beat(self) -> None:
        while not self._beat_stop.wait(2.0):
            self._flush()

    # ---- stop signals
    def _on_signal(self, signum, _frame) -> None:
        if self._stop_signal:  # already stopping: a second signal must not cut the cleanup short
            return
        self._stop_signal = signum
        if not self._held:
            raise SystemExit(0)

    @contextmanager
    def _hold(self):
        """Hold a stop signal back until the block ends. Raised between the start of a process and the assignment
        that records it, the signal would orphan the process."""
        self._held = True
        try:
            yield
        finally:
            self._held = False
        if self._stop_signal:
            raise SystemExit(0)

    # ---- child process
    def _start(self) -> None:
        env = {**os.environ, "FACTORY_RELEASE": os.path.realpath(self.current).rsplit("/", 1)[-1]}
        cmd = shlex.split(self.cfg.deploy.serve_cmd) + ["--config", self.config_path]
        with self._hold():  # a group of its own, so that all of it can be stopped, also when serve_cmd is a wrapper
            self.child = subprocess.Popen(cmd, cwd=self.current, env=env, start_new_session=True)

    def _stop(self) -> None:
        if self.child:
            stop_process(self.child, 30)
        self.child = None

    def _try_start(self) -> bool:
        """False if the server could not be started at all, e.g. a `serve_cmd` that the release does not have."""
        try:
            self._start()
        except OSError as e:
            log.error("cannot start the server: %s", e)
            return False
        return True

    def _keep_serving(self) -> None:
        """Start the server again if it has exited, or could not be started."""
        if self.child is not None and self.child.poll() is None:
            return
        log.warning("server is not running; restarting")
        self._stop()  # what it left behind may still hold the port
        self._try_start()

    def healthy(self) -> bool:
        deadline = time.time() + self.cfg.deploy.health_timeout
        ok = False
        while not self._stop_signal and time.time() < deadline:
            if self.child and self.child.poll() is not None:
                break
            try:
                if httpx.get(self.cfg.deploy.health_url, timeout=2).status_code == 200:
                    ok = True
                    break
            except httpx.HTTPError:
                pass
            time.sleep(1)
        if self._stop_signal:  # Python drops the handler's SystemExit if it lands in a finalizer or weakref callback
            raise SystemExit(0)
        return ok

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
            new = build_release(self.cfg.deploy, target.code_repo, sha, self.releases, hold=self._hold,
                                while_waiting=self._keep_serving)  # a crash must not wait for the build
        except Exception as e:  # the detail (build output) stays in this log, not in the status the UI shows
            log.error("build/smoke failed, keeping current release: %s", e)
            self._set("failed", sha[:12], "The build or smoke test failed; the running release is unchanged.", "deploy")
            return False
        self._set("restarting", sha[:12], "Restarting onto the new release.", "deploy")
        try:
            self._stop()
            self._point_current(new)
            ok = self._try_start() and self.healthy()
            if not ok:
                log.error("the new release did not start or become healthy; rolling back")
                self._stop()
                if previous:
                    self._point_current(previous)
                    self._try_start()
        except BaseException:  # stopped half-way: `current` must not keep naming a release that was never verified
            if previous:
                self._point_current(previous)
            raise
        if ok:
            self._set("healthy", sha[:12], "The new release is running.", "deploy")
            git("tag", "-f", "last-good", sha, cwd=new, check=False)
            git("push", "-q", "-f", "origin", "refs/tags/last-good", cwd=new, check=False,
                while_waiting=self._keep_serving)
            log.info("deployed %s", sha)
            self._prune([new, previous] if previous else [new])
            return True
        self._set("rolled_back", sha[:12], "The new release did not become healthy; the previous release was restored."
                  if previous else "The new release did not become healthy and there was no previous release.", "deploy")
        return False

    def _prune(self, protect: list[Path]) -> None:
        try:
            removed = prune_releases(self.releases, self.cfg.deploy.keep_releases, protect)
        except OSError as e:  # the deploy itself succeeded
            log.warning("cannot prune old releases: %s", e)
            return
        if removed:
            log.info("pruned old releases: %s", ", ".join(removed))

    def restart(self) -> bool:
        """Restart the running release (a new process, same code)."""
        name = self._release_name()
        self._set("restarting", name, "Restarting the factory.", "restart")
        self._stop()
        if self._try_start() and self.healthy():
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
        elif not self.cfg.deploy.enabled:  # an old request, or the server read a newer factory.toml than we did
            log.error("not deploying %s: [deploy] enabled is false", sha)
            self._set("failed", sha[:12], "Deploys are off ([deploy] enabled = false) in the config this supervisor "
                      "started with; the running release is unchanged.", "deploy")
        else:
            self.deploy(sha)

    def run(self) -> None:
        if not self.current.exists():
            raise SystemExit(f"no release at {self.current}; bootstrap one with `factory release <sha>`")
        if not self.cfg.deploy.enabled:
            log.warning("[deploy] enabled is false: merges are not deployed; restarts from Controls still work")
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            if signal.getsignal(sig) != signal.SIG_IGN:  # ignored on purpose, as under nohup
                signal.signal(sig, self._on_signal)
        last = read_status(self.cfg.data_dir)
        try:
            self._start()
            if last.get("state") in ACTIVE or last.get("message") == INTERRUPTED:  # or nobody would learn of it
                self._set("failed", str(last.get("sha", "")), INTERRUPTED, str(last.get("action", "")))
            else:
                self._set("idle", self._release_name())
            threading.Thread(target=self._beat, daemon=True, name="deploy-heartbeat").start()
            while not self._stop_signal:
                time.sleep(2)
                self._keep_serving()
                self.handle_request()
        finally:
            self._stop_signal = self._stop_signal or signal.SIGTERM  # stopping, whatever the reason
            log.info("stopping")
            self._beat_stop.set()
            if self._state["state"] in ACTIVE:
                self._set("failed", self._state["sha"], INTERRUPTED, self._state["action"])
            else:
                self._flush()
            self._stop()


def _parse_request(req) -> tuple[str, str] | None:
    """(action, sha) from a request, or None if it is not one. A request without `action` (an older server) deploys."""
    if not isinstance(req, dict) or "sha" not in req:
        return None
    action = req.get("action", "deploy")
    return (action, str(req["sha"])) if action in ACTIONS else None
