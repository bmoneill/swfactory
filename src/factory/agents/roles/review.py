from __future__ import annotations

from ...agents.context import ContextBuilder
from .base import execute_role, record_note

MAX_DIFF = 40_000


def run(fx, target: str, issue_id: str):
    store, repo = fx.stores[target], fx.repos[target]
    issue = store.get(issue_id)
    repo.sync()
    diff = repo.diff(issue.branch)
    if len(diff) > MAX_DIFF:
        diff = diff[:MAX_DIFF] + "\n[diff truncated]"
    extra = f"Branch under review: {issue.branch} @ {issue.head_sha}\n\nDiff against {repo.main_ref}:\n{diff}"
    with repo.worktree(start=issue.head_sha) as wt:
        ctx = ContextBuilder(fx.cfg.targets[target], wt, store, repo).build(
            issue, extra_task=extra, max_steps=fx.cfg.orchestrator.max_steps)
        out = execute_role(fx, role="review", target=target, issue_id=issue_id, root=wt, context=ctx,
                           branch=issue.head_sha)  # `branch` records the reviewed head sha (see Db.has_run)
    record_note(fx, out, target=target, issue_id=issue_id, role="review", head_sha=issue.head_sha)
    return out
