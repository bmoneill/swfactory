from __future__ import annotations

from ...core.db import now
from .base import execute_role
from ..context import Context


def gather(fx) -> tuple[str, list[dict]]:
    db = fx.db
    since = db.kv_get("retro.last", "1970-01-01T00:00:00Z")
    fb = db.list_feedback("new")
    lines = ["## New agent feedback (untrusted evidence)"]
    for f in fb:
        lines.append(f"- #{f['id']} [{f['category']}/{f['severity'] or '-'}] run={f['run_id']} role={f['role']} "
                     f"target={f['target']} issue={f['issue_id'] or '-'} step={f['step_ref']}: {f['text']}")
    if not fb:
        lines.append("(none)")
    lines.append("\n## Runs finished since last retro")
    for r in db.runs_finished_since(since):  # by finish: a run still going at the last retro had no outcome yet
        if r["role"] == "retro" and r["outcome"] == "ok":
            continue
        lines.append(f"- {r['id']} {r['role']} {r['target']}/{r['issue_id']} outcome={r['outcome']} "
                     f"prompt=v{r['prompt_version']} {(r['summary'] or '')[:160]}")
    lines.append("\n## Issues previously filed by Retro and their fate")
    for name, store in fx.stores.items():
        for i in store.list():
            if i.origin.startswith("agent:retro:"):
                reasons = [h["trailers"].get("Reason", "") for h in store.history(i.id)
                           if h["trailers"].get("To") == "rejected"]
                lines.append(f"- {name}/{i.id} [{i.status.value}] {i.title} {('reason: ' + reasons[-1]) if reasons else ''}")
    return "\n".join(lines), fb


def run(fx):
    target = fx.cfg.factory_target
    seen = now()  # the next retro looks at what finishes from here on, not from when this one ends
    text, fb = gather(fx)
    ctx = Context({}, text, {"layers": [{"layer": "retro-input", "chars": len(text)}]})
    out = execute_role(fx, role="retro", target=target, issue_id=None, root=None, context=ctx,
                       allowed_targets=tuple(fx.cfg.targets))
    r = out.result
    if r.deferred:  # paused / daily cap: the feedback stays new and retro runs again when budget allows
        fx.db.finish_run(out.run_id, outcome="deferred", summary=r.error)
        return out
    if r.stop_reason == "finish":
        # leftover feedback was reviewed but not actioned. Only a completed retro may say so: a run cut short
        # (budget, step limit, error) may never have looked at it, and it must not silently vanish.
        left = [f["id"] for f in fx.db.list_feedback("new") if f["id"] in {x["id"] for x in fb}]
        if left:
            fx.db.set_feedback_status(left, "dismissed", retro_run_id=out.run_id, reason="reviewed by retro; no action")
    if r.stop_reason in ("finish", "stopped"):  # a failed retro is still due; the scheduler tries it again
        fx.db.kv_set("retro.last", seen)
    fx.db.finish_run(out.run_id, outcome="ok" if r.stop_reason == "finish" else r.stop_reason,
                     summary=r.summary or r.error)
    return out
