from __future__ import annotations

from ...core.models import agent
from ...agents.context import ContextBuilder
from .base import execute_role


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
    r = out.result
    if r.deferred:  # paused / daily cap: no note; Db.has_run ignores deferred runs, so this is retried later
        fx.db.finish_run(out.run_id, outcome="deferred", summary=r.error)
        return out
    note = r.summary if r.stop_reason == "finish" else f"(triage did not complete: {r.stop_reason} {r.error})"
    store.comment(issue_id, author=agent("triage", out.run_id), body=note or "(empty)", kind="triage", run=out.run_id)
    fx.db.finish_run(out.run_id, outcome="ok" if r.stop_reason == "finish" else r.stop_reason, summary=note)
    return out
