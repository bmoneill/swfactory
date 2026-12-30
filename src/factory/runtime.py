"""Factory: wires config, db, budget, issue stores, code repos, LLM and sandbox factories."""
from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path

from .core.config import Config, is_local_repo
from .core.db import Db
from .core.events import EventBus
from .core.files import private_dir
from .issues.store import IssueStore
from .llm.base import MeteredClient
from .llm.pricing import Price
from .llm.registry import get_client
from .orchestrator.budget import Budget
from .sandbox.docker import make_sandbox
from .vcs.git import GitError, git, init_bare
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
            if is_local_repo(url) and not Path(url).exists():
                init_bare(url)


def _heads(url: str) -> str:
    """The branches of the repo at `url`. Run outside any checkout: git gives up at once in a directory whose .git
    points nowhere, which is what a worktree looks like inside the sandbox."""
    return git("ls-remote", "--heads", url, cwd="/")


def check_remotes(cfg: Config) -> str:
    """Describe the repos the first start cannot read, or "". Repos that are already cloned are not contacted: a git
    host that is down for a while must not keep an existing install from starting."""
    problems = []
    for name, t in cfg.targets.items():
        for key, url, kind in (("code_repo", t.code_repo, "code"), ("issues_repo", t.issues_repo, "issues")):
            if url and not (cfg.data_dir / kind / name / ".git").exists():
                try:
                    _heads(url)
                except GitError as e:
                    problems.append(f"  [targets.{name}] {key} = {url}\n    {' '.join(e.out.split())}")
    if not problems:
        return ""
    return ("cannot read these repos. Check the URL, the network and your git credentials; remote repos must exist "
            "already:\n" + "\n".join(problems))


def unseeded_repos(fx: Factory) -> str:
    """Describe the code repos that have no main branch, with the commands to create it, or "". No run can start
    without one. The factory does not commit to it by itself: existing code could then no longer be pushed there."""
    problems = []
    for name, repo in fx.repos.items():
        if repo.remote_head(repo.main):
            continue
        try:  # the clone is behind until the first run fetches
            refs = _heads(repo.remote)
        except GitError as e:
            problems.append(f"[targets.{name}] {repo.remote}: cannot read it: {' '.join(e.out.split())}")
            continue
        heads = [line.split("refs/heads/", 1)[1] for line in refs.splitlines()]
        if repo.main in heads:
            continue
        url, seed = shlex.quote(repo.remote), shlex.quote(f"{name}-seed")
        dest = shlex.quote(f"HEAD:refs/heads/{repo.main}")
        lines = [f"[targets.{name}] {repo.remote}: " + (f"has no branch {repo.main!r}" if heads else "is empty"),
                 "  push existing code, from a checkout of it:",
                 f"    git push {url} {dest}"]
        if heads:
            lines += ["  or name the branch to use in the config, for example:",
                      f"    main_branch = {json.dumps(heads[0])}"]
        else:
            lines += ["  or start with an empty commit:",
                      f"    git init {seed} && git -C {seed} commit --allow-empty -m \"Initial commit\" && "
                      f"git -C {seed} push {url} {dest}"]
        problems.append("\n".join(lines))
    if not problems:
        return ""
    return ("these code repos have no main branch, so no agent could work on them. Create it, or remove the target "
            "from the config, then start again.\n\n" + "\n\n".join(problems))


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
