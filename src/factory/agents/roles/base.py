"""Shared plumbing for running one agent role: prompt -> run record -> loop."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ...core.models import agent
from ...agents.context import Context
from ...agents.loop import AgentResult, run_agent
from ...agents.prompts import render
from ...agents.tools import ToolContext


@dataclass
class RoleOutcome:
    run_id: str
    result: AgentResult


def record_note(fx, out: RoleOutcome, *, target: str, issue_id: str, role: str, head_sha: str = "") -> None:
    """Post a triage or review note on its issue and finish the run. A run that did not complete is tried again
    later (see Scheduler), so its note is not repeated if the issue's last comment already says the same."""
    r, store = out.result, fx.stores[target]
    if r.deferred:  # paused / daily cap: no note; the run is retried when the budget allows
        fx.db.finish_run(out.run_id, outcome="deferred", summary=r.error)
        return
    done = r.stop_reason == "finish"
    note = (r.summary if done else f"({role} did not complete: {r.stop_reason} {r.error})") or "(empty)"
    last = store.comments(issue_id)[-1:]
    if done or not last or (last[0].kind, last[0].body) != (role, note.strip()):
        store.comment(issue_id, author=agent(role, out.run_id), body=note, kind=role, run=out.run_id)
    fx.db.finish_run(out.run_id, outcome="ok" if done else r.stop_reason, summary=r.summary if done else r.error or note,
                     head_sha=head_sha)


def execute_role(fx, *, role: str, target: str, issue_id: str | None, root: Path | None, context: Context,
                 branch: str = "", allowed_targets: tuple[str, ...] = ()) -> RoleOutcome:
    t = fx.cfg.targets[target]
    o = fx.cfg.orchestrator
    variables = {"target": target, "test_cmd": t.test_cmd, "max_steps": o.max_steps,
                 "protected_paths": ", ".join(t.protected_paths) or "none"}
    prompt = render(role, variables, context.system_sections)
    run_id = fx.db.create_run(target=target, issue_id=issue_id or "", role=role, model=fx.cfg.model_for(role),
                              prompt_path=prompt.path, prompt_version=prompt.version,
                              release_sha=fx.release, branch=branch)
    idx = [0]

    def record(kind, payload):
        idx[0] += 1
        fx.db.add_step(run_id, idx[0], kind, payload)

    record("context", context.report)
    record("system", {"prompt": prompt.path, "version": prompt.version, "text": prompt.system})
    ctx = ToolContext(fx=fx, target=target, role=role, run_id=run_id, actor=agent(role, run_id),
                      issue_id=issue_id, sandbox=fx.sandbox(root, target) if root else None, test_cmd=t.test_cmd,
                      allowed_targets=allowed_targets or (target,))
    result = run_agent(llm=fx.llm(role, target, run_id), system=prompt.system, user_message=context.user_message,
                       allowed=prompt.tools, ctx=ctx, max_steps=o.max_steps, record=record,
                       max_tokens=fx.cfg.max_output_for(role),
                       should_stop=lambda: fx.db.stop_requested(run_id))
    return RoleOutcome(run_id, result)
