"""Release building and the deploy request channel (server -> supervisor)."""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from ..core.config import DeployConfig
from ..vcs.git import git


def request_deploy(data_dir: Path, sha: str) -> None:
    d = Path(data_dir) / "deploy"
    d.mkdir(parents=True, exist_ok=True)
    (d / "request.json").write_text(json.dumps({"sha": sha, "time": time.time()}))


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
