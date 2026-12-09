"""UNSANDBOXED execution. Tests and smoke only; refuses to start unless FACTORY_ALLOW_UNSAFE=1."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .base import ExecResult, Sandbox, SandboxError


class LocalSandbox(Sandbox):
    def __init__(self, root: Path, timeout: int = 600, env: dict[str, str] | None = None):
        if os.environ.get("FACTORY_ALLOW_UNSAFE") != "1":
            raise SandboxError("LocalSandbox is unsandboxed; set FACTORY_ALLOW_UNSAFE=1 to use it (tests only)")
        self.root, self.timeout, self.extra_env = Path(root), timeout, dict(env or {})

    def run(self, command: str, timeout: int | None = None) -> ExecResult:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.root), "LANG": "C.UTF-8", **self.extra_env}
        try:
            p = subprocess.run(["sh", "-c", command], cwd=self.root, env=env, capture_output=True, text=True,
                               timeout=timeout or self.timeout)
            return ExecResult(p.returncode, p.stdout + p.stderr)
        except subprocess.TimeoutExpired as e:
            out = (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
            return ExecResult(124, out + "\n[timed out]", True)
