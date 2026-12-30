from __future__ import annotations

from ...agents.context import ContextBuilder
from .base import execute_role, record_note


def run(fx, target: str, issue_id: str):
    store, repo = fx.stores[target], fx.repos[target]
    issue = store.get(issue_id)
    repo.sync()
    others = "\n".join(f"- {i.id} [{i.status.value}] {i.title}" for i in store.list() if i.id != issue_id)
    extra = "Existing issues (check for duplicates):\n" + (others or "(none)")
    if repo.rev(repo.main_ref) is None:
        raise RuntimeError("code repo has no main branch yet")
    with repo.worktree() as wt:
        ctx = ContextBuilder(fx.cfg.targets[target], wt, store, repo).build(
            issue, extra_task=extra, max_steps=fx.cfg.orchestrator.max_steps)
        out = execute_role(fx, role="triage", target=target, issue_id=issue_id, root=wt, context=ctx)
    record_note(fx, out, target=target, issue_id=issue_id, role="triage")
    return out
