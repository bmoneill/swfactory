"""View-model for the issue detail page: a latest-first timeline, run rows, and the "is anything still moving?" test
that decides when the live fragments stop polling."""
from __future__ import annotations

from ..core.models import Status
from .present import humanize, role_label, run_active, status_tone, summarize

# Statuses where the orchestrator is (or is about to be) working on the issue, so the page may still change.
ACTIVE_STATUSES = frozenset({Status.ACCEPTED, Status.IN_PROGRESS, Status.CHANGES_REQUESTED})

# comment kind -> (title, tone)
COMMENT_KINDS = {
    "plan": ("Plan", "indigo"), "review": ("Review", "violet"), "question": ("Question", "orange"),
    "answer": ("Answer", "blue"), "feedback": ("Requested Changes", "pink"), "decision": ("Decision", "gray"),
    "merge_failure": ("Merge Failed", "red"), "failure": ("Failure", "red"), "summary": ("Summary", "teal"),
    "triage": ("Triage", "teal"), "comment": ("Comment", "gray"),
}
SUMMARY_LIMIT = 200
_RERUN_STATUS = {"triage": Status.PROPOSED.value, "review": Status.IN_REVIEW.value}


def comment_kind(kind: str) -> tuple[str, str]:
    return COMMENT_KINDS.get(kind, (humanize(kind) or "Comment", "gray"))


def _same_text(a: str, b: str) -> bool:
    return " ".join((a or "").split()) == " ".join((b or "").split())


def _text_block(text: str) -> dict:
    """A concise one/two-line summary plus the full text when it says more than the summary does."""
    text = (text or "").strip()
    short = summarize(text, SUMMARY_LIMIT)
    return {"summary": short, "full": text if text and not _same_text(short, text) else ""}


def is_live(issue, runs: list[dict]) -> bool:
    """True while the page can still change on its own: a run is going or the orchestrator owns the issue."""
    return (any(run_active(r) for r in runs) or issue.status in ACTIVE_STATUSES
            or any(r.get("rerun_requested") and r["rerun"] == issue.status.value for r in run_rows(runs)))


def build_timeline(store, issue, runs: list[dict]) -> list[dict]:
    """Timeline entries, newest first. Running runs are shown on top as live items."""
    bodies = {c.n: c for c in issue.comments}
    run_role = {r["id"]: r["role"] for r in runs}
    history = store.history(issue.id)  # oldest first; same-second commits keep their commit order
    entries = []
    for i, h in enumerate(history):
        t = h["trailers"]
        actor, action, run = t.get("Actor", ""), t.get("Action", ""), t.get("Run", "")
        e = {"kind": action, "date": h["date"], "sha": h["sha"][:8], "actor": actor, "run": run,
             "run_label": f"{role_label(run_role[run])} run" if run in run_role else ("Run" if run else ""),
             "to": t.get("To", ""), "from": t.get("From", ""), "reason": _text_block(t.get("Reason", "")),
             "tone": "gray", "title": ""}
        if action in ("transition", "create"):
            e["tone"] = status_tone(e["to"])
        elif action == "comment":
            c = bodies.get(int(t["Comment"])) if t.get("Comment") else None
            kind = (c.kind if c else t.get("Kind", "")) or "comment"
            e["title"], e["tone"] = comment_kind(kind)
            e["body"] = _text_block(c.body if c else "")
            e["comment_kind"] = kind
            # A decision/feedback comment is repeated verbatim as the reason of the transition that follows it.
            nxt = history[i + 1]["trailers"] if i + 1 < len(history) else {}
            if (c and kind in ("decision", "feedback") and nxt.get("Action") == "transition"
                    and nxt.get("Actor") == actor and _same_text(nxt.get("Reason", ""), c.body)):
                continue
        elif action == "edit":
            e["title"] = f"edited the {' and '.join(t['Fields'].split(', '))}" if t.get("Fields") else "edited the issue"
        else:
            e["title"] = humanize(action) or "Update"
        entries.append(e)
    entries.reverse()
    live = [{"kind": "run", "date": r["started"], "sha": f"run-{r['id']}", "actor": f"agent:{r['role']}:{r['id']}", "run": r["id"],
             "run_label": f"{role_label(r['role'])} run", "role": r["role"], "tone": "blue", "row": r}
            for r in sorted((r for r in runs if run_active(r)), key=lambda r: (r["started"], r["id"]), reverse=True)]
    return live + entries


def run_rows(runs: list[dict]) -> list[dict]:
    """Runs newest first (list_runs already orders them so), each with a one-line summary. `rerun` is set on a role's
    latest run if that run did not complete: the issue status in which it can be started again."""
    rows, seen = [], set()
    for r in sorted(runs, key=lambda r: (r["started"] or "", r["id"]), reverse=True):
        block = _text_block(r.get("summary") or "")
        failed = r["role"] not in seen and not run_active(r) and r.get("outcome") != "ok"
        seen.add(r["role"])
        rows.append({**r, "line": block["summary"] or f"{role_label(r['role'])} run", "full": block["full"],
                     "rerun": _RERUN_STATUS.get(r["role"], "") if failed else ""})
    return rows
