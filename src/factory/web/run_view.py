"""View models for the runs pages: turns raw run rows and agent steps into short, human-readable pieces.

Agent output (prose, tool arguments, tool output, prompts) is *never* shown inline: every step gets a one-line title and
summary, and the raw material is returned as ``sections`` for the template to fold into ``<details class="raw">``.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from urllib.parse import urlencode

from .present import duration, humanize, outcome_label, role_label, run_active, run_outcome, summarize

# argument names worth showing, in order of preference, when a one-line description of a tool call is wanted
_ARG_KEYS = ("path", "command", "pattern", "title", "text", "summary", "feedback_ids", "reason")

# tool name -> colour tone for the timeline node
_TOOL_TONES = {"read_file": "teal", "list_dir": "teal", "search": "teal", "view_image": "teal",
               "write_file": "indigo", "apply_patch": "indigo", "run_command": "violet", "run_tests": "violet",
               "post_plan": "blue", "create_issue": "pink", "ask_question": "orange", "give_feedback": "amber",
               "dismiss_feedback": "gray", "finish": "green"}

# friendlier titles for the tools that end a run or talk to people; everything else is "Ran <Tool Name>"
_TOOL_TITLES = {"finish": "Finished the run", "give_feedback": "Left feedback", "post_plan": "Posted a plan",
                "ask_question": "Asked a question", "create_issue": "Filed an issue", "run_tests": "Ran the tests",
                "dismiss_feedback": "Dismissed feedback"}

_STOP_REASONS ={"budget": "Stopped: over budget", "llm_error": "Stopped: model error",
                 "step_limit": "Stopped: step limit reached",
                 "stopped": "Stopped by a user",
                 "max_tokens": "Stopped: the model's reply was cut off",
                 "refusal": "Stopped: the model refused",
                 "context_window": "Stopped: the context window is full"}


@dataclass
class Section:
    label: str
    text: str
    code: bool = True  # monospace block; False for prose


@dataclass
class StepView:
    id: str                   # stable DOM id for the <details>, e.g. "step-7"
    n: int                    # 1-based position in the run
    kind: str                 # normalised kind: tool | assistant | system | message | context | stop | nudge | other
    title: str
    tone: str = "gray"
    summary: str = ""         # one line about the arguments / what was said
    result: str = ""          # one line about the output
    quiet: bool = False       # low-value step; render small
    sections: list[Section] = field(default_factory=list)
    when: str = ""            # ISO timestamp

    @property
    def has_raw(self) -> bool:
        return bool(self.sections)


def fmt_num(n) -> str:
    """12345 -> ``12.3k``; small numbers are kept exact."""
    n = int(n or 0)
    if n < 10_000:
        return f"{n:,}"
    if n < 1_000_000:
        return f"{n / 1000:.1f}k".replace(".0k", "k")
    return f"{n / 1_000_000:.1f}M".replace(".0M", "M")


def _text(v) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    try:
        return json.dumps(v, indent=2, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(v)


def _blocks(payload: dict, btype: str) -> list[dict]:
    content = payload.get("content") if isinstance(payload, dict) else None
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict) and b.get("type") == btype]


def _message_text(payload: dict) -> str:
    texts = [b.get("text") or "" for b in _blocks(payload, "TextBlock")]
    if not texts and isinstance(payload, dict) and isinstance(payload.get("content"), str):
        texts = [payload["content"]]
    return "\n\n".join(t for t in texts if t)


def tool_label(name: str) -> str:
    return humanize(name) or "Tool"


def args_summary(name: str, args, limit: int = 110) -> str:
    """A short human phrase for a tool call's arguments: the file path, command, pattern..."""
    if not isinstance(args, dict) or not args:
        return ""
    if name == "read_file" and "path" in args:
        lo, hi = args.get("start"), args.get("end")
        rng = f" (lines {lo}-{hi})" if lo and hi else ""
        return summarize(str(args["path"]), limit) + rng
    if name == "search" and "pattern" in args:
        where = f" in {args['path']}" if args.get("path") else ""
        return summarize(f"“{args['pattern']}”{where}", limit)
    for key in _ARG_KEYS:
        v = args.get(key)
        if v not in (None, "", [], {}):
            if isinstance(v, list):
                v = ", ".join(str(i) for i in v)
            return summarize(str(v), limit)
    return ""


def _output_summary(output: str, is_error: bool) -> str:
    if not output or not str(output).strip():
        return "No output"
    return summarize(str(output), 140) or "Output hidden"


def step_view(step: dict, n: int | None = None) -> StepView:
    """Turn one ``steps`` row (``idx``, ``kind``, ``payload``, ``created``) into a :class:`StepView`."""
    payload = step.get("payload")
    kind = str(step.get("kind") or "")
    num = n if n is not None else int(step.get("idx") or 0)
    sid = f"step-{step.get('idx', num)}"
    base = dict(id=sid, n=num, when=step.get("created") or "")
    p = payload if isinstance(payload, dict) else {}

    if kind == "tool":
        name = str(p.get("name") or "")
        err = bool(p.get("is_error"))
        out = _text(p.get("output"))
        title = f"{tool_label(name)} failed" if err else _TOOL_TITLES.get(name) or f"Ran {tool_label(name)}"
        v = StepView(kind="tool", title=title,
                     tone="red" if err else _TOOL_TONES.get(name, "gray"),
                     summary=args_summary(name, p.get("arguments")), result=_output_summary(out, err), **base)
        if p.get("arguments"):
            v.sections.append(Section("Arguments", _text(p["arguments"])))
        v.sections.append(Section("Output", out or "(empty)"))
        return v

    if kind in ("assistant", "message"):
        text = _message_text(p)
        calls = _blocks(p, "ToolCall")
        if kind == "message" and p.get("role", "user") == "user":
            v = StepView(kind="message", title="Task given to the agent", tone="gray",
                         summary="The issue and its context" if text else "", quiet=True, **base)
            if text:
                v.sections.append(Section("Message", text, code=False))
            return v
        names = ", ".join(tool_label(str(c.get("name") or "")) for c in calls)
        if text:
            v = StepView(kind="assistant", title="Agent said", tone="blue", summary=summarize(text, 200), **base)
            v.sections.append(Section("Full message", text, code=False))
        else:
            v = StepView(kind="assistant", title="Decided what to do next", tone="gray",
                         summary=f"Calling {names}" if names else "", quiet=True, **base)
        usage = p.get("usage")
        if isinstance(usage, dict) and (usage.get("input_tokens") or usage.get("output_tokens")):
            v.result = f"{fmt_num(usage.get('input_tokens'))} tokens in, {fmt_num(usage.get('output_tokens'))} out"
        return v

    if kind == "system":
        label = humanize(str(p.get("prompt") or "").rsplit("/", 1)[-1].removesuffix(".md"))
        v = StepView(kind="system", title="Instructions given to the agent", tone="violet",
                     summary=(f"{label} prompt" + (f", version {p['version']}" if p.get("version") else ""))
                     if label else "", quiet=True, **base)
        if p.get("text"):
            v.sections.append(Section("Instructions", _text(p["text"]), code=False))
        return v

    if kind == "context":
        layers = p.get("layers") if isinstance(p.get("layers"), list) else []
        chars = sum(int(layer.get("chars") or 0) for layer in layers if isinstance(layer, dict))
        v = StepView(kind="context", title="Gathered context", tone="teal",
                     summary=f"{len(layers)} sources, about {fmt_num(chars)} characters" if layers else "",
                     quiet=True, **base)
        v.sections.append(Section("Context report", _text(payload)))
        return v

    if kind == "stop":
        reason = str(p.get("reason") or "")
        v = StepView(kind="stop", title=_STOP_REASONS.get(reason, "Stopped: " + (humanize(reason) or "unknown")),
                     tone="amber", summary=summarize(str(p.get("detail") or ""), 160), **base)
        if p:
            v.sections.append(Section("Details", _text(payload)))
        return v

    if kind == "nudge":
        return StepView(kind="nudge", title="Reminded the agent to continue", tone="gray", quiet=True, **base)

    v = StepView(kind="other", title=humanize(kind) or "Step", tone="gray", **base)
    if payload not in (None, "", {}, []):
        v.sections.append(Section("Raw data", _text(payload)))
    return v


def steps_feed(steps: list[dict]) -> list[StepView]:
    """Activity feed, latest first."""
    return [step_view(s, i) for i, s in enumerate(steps, 1)][::-1]


def run_view(run: dict, issue_title: str = "") -> dict:
    """Everything a template needs to show a run header: pre-formatted so the template stays dumb."""
    active = run_active(run)
    return {
        "id": run["id"], "role": run.get("role") or "", "target": run.get("target") or "",
        "issue_id": run.get("issue_id") or "", "issue_title": issue_title,
        "outcome": run_outcome(run), "active": active,
        "started": run.get("started") or "",
        "duration": duration(run.get("started"), None if active else run.get("finished")),
        "tokens_in": fmt_num(run.get("tokens_in")), "tokens_out": fmt_num(run.get("tokens_out")),
        "tokens_total": fmt_num((run.get("tokens_in") or 0) + (run.get("tokens_out") or 0)),
        "cost": float(run.get("cost") or 0),
        "headline": summarize(run.get("summary"), 160) or f"{role_label(run.get('role'))} run",
    }


def summary_is_short(text: str | None, limit: int = 280) -> bool:
    t = (text or "").strip()
    return 0 < len(t) <= limit and t.count("\n") < 4


# ---------------------------------------------------------------- page contexts (used by routes/views.py)
def _issue_title(fx, target: str, issue_id: str) -> str:
    if not issue_id or target not in fx.stores:
        return ""
    try:
        return fx.stores[target].get(issue_id).title
    except Exception:  # noqa: BLE001 - a missing or unreadable issue just means no title is shown
        return ""


def runs_list_context(fx, role: str = "", state: str = "", limit: int = 200) -> dict:
    """Template context for the runs list (and its live fragment). ``role`` / ``state`` are optional filters."""
    titles = {(n, i.id): i.title for n, st in fx.stores.items() for i in st.list()}
    all_rows = [run_view(r, titles.get((r["target"], r["issue_id"]), "")) for r in fx.db.list_runs(limit=limit)]
    rows = [r for r in all_rows if (not role or r["role"] == role) and (not state or r["outcome"] == state)]
    role_order = ["triage", "implement", "review", "retro"]
    roles = sorted({r["role"] for r in all_rows if r["role"]},
                   key=lambda k: (role_order.index(k) if k in role_order else 9, k))
    states = sorted({r["outcome"] for r in all_rows if r["outcome"]}, key=lambda k: (k != "running", outcome_label(k)))

    def chip_url(r: str, s: str) -> str:
        q = urlencode({k: v for k, v in (("role", r), ("state", s)) if v})
        return "/runs" + (f"?{q}" if q else "")

    return {"rows": rows, "total": len(all_rows), "running_count": sum(1 for r in all_rows if r["active"]),
            "role_f": role, "state_f": state, "filtered": bool(role or state), "chip_url": chip_url,
            "role_chips": [(k, role_label(k)) for k in roles], "state_chips": [(k, outcome_label(k)) for k in states],
            "live_qs": chip_url(role, state).removeprefix("/runs")}


def run_detail_context(fx, run_id: str) -> dict | None:
    from ..orchestrator import artifacts as artifact_store

    run = fx.db.get_run(run_id)
    if not run:
        return None
    return {"run": run, "rv": run_view(run, _issue_title(fx, run["target"], run["issue_id"])),
            "feed": steps_feed(fx.db.steps(run_id)), "summary_short": summary_is_short(run.get("summary")),
            "artifacts": [artifact_store.describe(a) for a in fx.db.list_artifacts(run_id)]}
