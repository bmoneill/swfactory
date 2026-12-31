"""Docker sandbox: worktree mounted at /work, no network, resource limits, no credentials, and no environment
except the non-secret variables listed in the sandbox config."""
from __future__ import annotations

import logging
import os
import subprocess
import uuid
from pathlib import Path

from ..core.config import SandboxConfig
from .base import ExecResult, Sandbox
from .process import run_bounded

log = logging.getLogger("factory.sandbox")

WORKSPACE_LABEL = "factory.workspace"  # on every container, so that leftovers can be found again
# The factory enforces the time limit and kills the container; if it has been restarted meanwhile, nobody would. So the
# container also ends itself, this much later. `timeout` is not the container's first process: the kernel would ignore
# the kill that busybox's sends from inside. Images without `timeout` run the command as it is.
GRACE_SECONDS = 30
TIME_LIMITED = ('if command -v timeout >/dev/null; then timeout -s KILL "$1" sh -c "$2"; exit $?; fi; '
                'exec sh -c "$2"')


def _docker(*args: str) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60, check=True).stdout


def remove_leftovers(work_root: Path) -> None:
    """Remove the containers of workspaces below `work_root`, left by a factory process that is gone. Only for the
    start of the one factory that uses `work_root`: it removes running containers."""
    root = Path(work_root).resolve()
    try:
        out = _docker("ps", "-a", "--filter", f"label={WORKSPACE_LABEL}", "--format",
                      f'{{{{.ID}}}}\t{{{{.Label "{WORKSPACE_LABEL}"}}}}')
        ids = [cid for cid, _, workspace in (line.partition("\t") for line in out.splitlines())
               if Path(workspace).is_relative_to(root)]
        if ids:
            log.warning("removing %d sandbox containers left by an earlier run", len(ids))
            _docker("rm", "-f", *ids)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("cannot remove leftover sandbox containers: %s", e)


class DockerSandbox(Sandbox):
    def __init__(self, root: Path, cfg: SandboxConfig):
        self.root, self.cfg = Path(root), cfg

    def run(self, command: str, timeout: int | None = None) -> ExecResult:
        name = f"factory-{uuid.uuid4().hex[:12]}"
        c = self.cfg
        limit = timeout or c.timeout
        cmd = ["docker", "run", "--rm", "--name", name, "--network", c.network, "--memory", c.memory,
               "--cpus", c.cpus, "--pids-limit", "512", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
               # run as the host user: files written to the worktree stay owned by (and removable by) the factory
               "--user", f"{os.getuid()}:{os.getgid()}",
               "-v", f"{self.root.resolve()}:/work", "-w", "/work", "-e", "HOME=/tmp",
               "--label", f"{WORKSPACE_LABEL}={self.root.resolve()}",
               # only the configured, non-secret variables: nothing is inherited from the factory's environment
               *[a for k, v in c.env.items() for a in ("-e", f"{k}={v}")],
               c.image, "sh", "-c", TIME_LIMITED, "sh", str(int(limit) + GRACE_SECONDS), command]

        def kill(p: subprocess.Popen) -> None:
            p.kill()  # the client first: it could still be about to start the container
            try:
                subprocess.run(["docker", "kill", name], capture_output=True, timeout=60)
            except subprocess.TimeoutExpired:
                log.warning("docker kill %s did not finish", name)
        return run_bounded(cmd, limit, kill)


def make_sandbox(cfg: SandboxConfig, root: Path) -> Sandbox:
    if cfg.kind == "local":
        from .local import LocalSandbox
        return LocalSandbox(root, cfg.timeout, cfg.env)
    return DockerSandbox(root, cfg)
