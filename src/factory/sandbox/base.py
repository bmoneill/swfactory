"""Sandbox interface. PROTECTED PATH. Commands run isolated, in the run's worktree, with no credentials."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


class SandboxError(Exception):
    pass


@dataclass
class ExecResult:
    exit_code: int
    output: str
    timed_out: bool = False


def confine(root: Path, rel: str | Path) -> Path:
    """Resolve `rel` (following symlinks) and require the result to stay inside `root` and outside .git.

    Workspaces are written by sandboxed code, so any path in them may be a symlink to a host file.
    Every host-side read or write of workspace content must go through this."""
    root = Path(root).resolve()
    p = (root / str(rel).lstrip("/")).resolve()
    if p != root and root not in p.parents:
        raise SandboxError(f"path escapes the workspace: {rel}")
    if ".git" in (part.lower() for part in p.relative_to(root).parts):
        raise SandboxError("access to .git is not allowed")
    return p


class Sandbox:
    root: Path

    def resolve(self, rel: str) -> Path:
        """Resolve a path inside the worktree; refuse escapes (including via symlinks) and .git."""
        return confine(self.root, rel)

    def run(self, command: str, timeout: int | None = None) -> ExecResult:
        raise NotImplementedError
