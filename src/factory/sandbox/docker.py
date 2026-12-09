"""Docker sandbox: worktree mounted at /work, no network, resource limits, no credentials, and no environment
except the non-secret variables listed in the sandbox config."""
from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path

from ..core.config import SandboxConfig
from .base import ExecResult, Sandbox


class DockerSandbox(Sandbox):
    def __init__(self, root: Path, cfg: SandboxConfig):
        self.root, self.cfg = Path(root), cfg

    def run(self, command: str, timeout: int | None = None) -> ExecResult:
        name = f"factory-{uuid.uuid4().hex[:12]}"
        c = self.cfg
        cmd = ["docker", "run", "--rm", "--name", name, "--network", c.network, "--memory", c.memory,
               "--cpus", c.cpus, "--pids-limit", "512", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
               # run as the host user: files written to the worktree stay owned by (and removable by) the factory
               "--user", f"{os.getuid()}:{os.getgid()}",
               "-v", f"{self.root.resolve()}:/work", "-w", "/work", "-e", "HOME=/tmp",
               # only the configured, non-secret variables: nothing is inherited from the factory's environment
               *[a for k, v in c.env.items() for a in ("-e", f"{k}={v}")],
               c.image, "sh", "-c", command]
        limit = timeout or c.timeout
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=limit)
            return ExecResult(p.returncode, p.stdout + p.stderr)
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "kill", name], capture_output=True)
            return ExecResult(124, "[timed out]", True)


def make_sandbox(cfg: SandboxConfig, root: Path) -> Sandbox:
    if cfg.kind == "local":
        from .local import LocalSandbox
        return LocalSandbox(root, cfg.timeout, cfg.env)
    return DockerSandbox(root, cfg)
