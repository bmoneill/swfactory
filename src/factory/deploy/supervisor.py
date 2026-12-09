"""Supervisor: small, rarely changed. PROTECTED PATH.

Runs the `current` release as a child process; on a deploy request it builds + smoke-tests the new release,
switches the symlink, restarts, polls /healthz, and rolls back automatically on failure."""
from __future__ import annotations

import json
import logging
import os
import shlex
import signal
import subprocess
import time
from pathlib import Path

import httpx

from ..core.config import Config
from ..vcs.git import git
from .release import build_release

log = logging.getLogger("factory.supervisor")


class Supervisor:
    def __init__(self, cfg: Config, config_path: str):
        self.cfg, self.config_path = cfg, config_path
        self.releases = (Path(cfg.deploy.releases_dir) if Path(cfg.deploy.releases_dir).is_absolute()
                         else cfg.base_dir / cfg.deploy.releases_dir)
        self.current = self.releases / "current"
        self.request = cfg.data_dir / "deploy" / "request.json"
        self.child: subprocess.Popen | None = None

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
        try:
            new = build_release(self.cfg.deploy, target.code_repo, sha, self.releases)
        except Exception as e:
            log.error("build/smoke failed, keeping current release: %s", e)
            return False
        self._stop()
        self._point_current(new)
        self._start()
        if self.healthy():
            git("tag", "-f", "last-good", sha, cwd=new, check=False)
            git("push", "-q", "-f", "origin", "refs/tags/last-good", cwd=new, check=False)
            log.info("deployed %s", sha)
            return True
        log.error("health check failed; rolling back")
        self._stop()
        if previous:
            self._point_current(previous)
            self._start()
        return False

    def run(self) -> None:
        if not self.current.exists():
            raise SystemExit(f"no release at {self.current}; bootstrap one with `factory release <sha>`")
        self._start()
        try:
            while True:
                time.sleep(2)
                if self.child and self.child.poll() is not None:
                    log.warning("server exited; restarting")
                    self._start()
                if self.request.exists():
                    try:
                        sha = json.loads(self.request.read_text())["sha"]
                    finally:
                        self.request.unlink(missing_ok=True)
                    self.deploy(sha)
        finally:
            self._stop()
