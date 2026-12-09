from __future__ import annotations

from ...core.models import agent
from ...agents.context import ContextBuilder
from .base import execute_role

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
    r = out.result
    if r.deferred:  # paused / daily cap: no note; Db.has_run ignores deferred runs, so this is retried later
        fx.db.finish_run(out.run_id, outcome="deferred", summary=r.error)
        return out
    note = r.summary if r.stop_reason == "finish" else f"(review did not complete: {r.stop_reason} {r.error})"
    store.comment(issue_id, author=agent("review", out.run_id), body=note or "(empty)", kind="review", run=out.run_id)
    fx.db.finish_run(out.run_id, outcome="ok" if r.stop_reason == "finish" else r.stop_reason, summary=note,
                     head_sha=issue.head_sha)
    return out
