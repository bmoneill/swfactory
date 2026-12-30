"""Factory: wires config, db, budget, issue stores, code repos, LLM and sandbox factories."""
from __future__ import annotations

import subprocess
from pathlib import Path

from .core.config import Config
from .core.db import Db
from .core.events import EventBus
from .core.files import private_dir
from .issues.store import IssueStore
from .llm.base import MeteredClient
from .llm.pricing import Price
from .llm.registry import get_client
from .orchestrator.budget import Budget
from .sandbox.docker import make_sandbox
from .vcs.git import init_bare
from .vcs.worktree import CodeRepo


def release_sha() -> str:
    import os
    if os.environ.get("FACTORY_RELEASE"):
        return os.environ["FACTORY_RELEASE"]
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=Path(__file__).parent,
                             capture_output=True, text=True)
        return out.stdout.strip() if out.returncode == 0 else "dev"
    except OSError:
        return "dev"


def bootstrap_repos(cfg: Config) -> None:
    """Create any missing local bare repos (remote hosts are the operator's business)."""
    for t in cfg.targets.values():
        for url in (t.code_repo, t.issues_repo):
            if "://" not in url and ":" not in url.split("/")[0] and not Path(url).exists():
                init_bare(url)


class Factory:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        d = cfg.data_dir
        private_dir(d)
        self.db = Db(d / "factory.db")
        self.budget = Budget(cfg.budget, self.db)
        self.events = EventBus(cfg.hooks, self.db, cfg.server.public_url)
        self.stores: dict[str, IssueStore] = {}
        self.repos: dict[str, CodeRepo] = {}
        for name, t in cfg.targets.items():
            self.stores[name] = IssueStore(d / "issues" / name, t.issues_repo, name, on_event=self.events.emit)
            self.repos[name] = CodeRepo(d / "code" / name, t.code_repo, t.main_branch, d / "work" / name)
            self.repos[name].ensure()
        self.release = release_sha()

    def llm(self, role: str, target: str, run_id: str) -> MeteredClient:
        spec = self.cfg.model_for(role)
        override = self.cfg.prices.get(spec)
        return MeteredClient(get_client(spec), self.budget, target=target, run_id=run_id,
                             price=Price.from_list(override) if override else None)

    def sandbox(self, root: Path, target: str | None = None):
        """A sandbox for `root`, configured for `target` (its image, limits and env) when one is named."""
        return make_sandbox(self.cfg.sandbox_for(target), root)
