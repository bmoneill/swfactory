"""UNSANDBOXED execution. Tests and smoke only; refuses to start unless FACTORY_ALLOW_UNSAFE=1."""
from __future__ import annotations

import os
import signal
import subprocess
from pathlib import Path

from .base import ExecResult, Sandbox, SandboxError
from .process import run_bounded


def _kill_group(p: subprocess.Popen) -> None:
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):  # already gone (macOS says EPERM for a zombie)
        pass


class LocalSandbox(Sandbox):
    def __init__(self, root: Path, timeout: int = 600, env: dict[str, str] | None = None):
        if os.environ.get("FACTORY_ALLOW_UNSAFE") != "1":
            raise SandboxError("LocalSandbox is unsandboxed; set FACTORY_ALLOW_UNSAFE=1 to use it (tests only)")
        self.root, self.timeout, self.extra_env = Path(root), timeout, dict(env or {})

    def run(self, command: str, timeout: int | None = None) -> ExecResult:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.root), "LANG": "C.UTF-8", **self.extra_env}
        # a session of its own, so that killing the command also kills whatever it spawned
        return run_bounded(["sh", "-c", command], timeout or self.timeout, _kill_group, cwd=self.root, env=env,
                           start_new_session=True)
