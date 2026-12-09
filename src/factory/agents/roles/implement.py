from __future__ import annotations

from pathlib import Path

from ...agents.context import ContextBuilder
from .base import execute_role


def run(fx, target: str, issue_id: str, wt: Path, *, branch: str, extra_task: str = ""):
    """One implementation attempt inside an already-prepared worktree. The caller owns the run's final outcome."""
    store = fx.stores[target]
    ctx = ContextBuilder(fx.cfg.targets[target], wt, store, fx.repos[target]).build(
        store.get(issue_id), extra_task=extra_task, max_steps=fx.cfg.orchestrator.max_steps)
    return execute_role(fx, role="implement", target=target, issue_id=issue_id, root=wt, context=ctx, branch=branch)
