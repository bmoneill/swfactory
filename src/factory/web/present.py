"""Presentation helpers for the web UI: human-friendly labels, colour tones, short summaries.

Raw identifiers (``in_progress``, ``tests_failed``, ``implement``) never reach the screen; templates go through the
filters registered by :func:`install`. A *tone* is a colour name that maps to ``.t-<tone>`` classes in app.css.
"""
from __future__ import annotations

import re
from datetime import UTC, datetime

ROLE_LABELS = {"triage": "Triager", "implement": "Implementer", "review": "Reviewer", "retro": "Retro"}
ROLE_TONES = {"triage": "teal", "implement": "indigo", "review": "violet", "retro": "pink"}

STATUS_TONES = {"proposed": "violet", "accepted": "blue", "in_progress": "amber", "needs_info": "orange",
                "in_review": "indigo", "changes_requested": "pink", "blocked": "red", "merged": "green",
                "rejected": "gray"}

OUTCOME_LABELS = {"tests_passed": "Tests Passed", "tests_failed": "Tests Failed", "needs_info": "Needs Info",
                  "budget": "Over Budget", "deferred": "Deferred", "ok": "Done",
                  "llm_error": "Model Error", "no_finish": "Did Not Finish",
                  "max_tokens": "Reply Cut Off", "refusal": "Model Refused", "context_window": "Context Full"}
OUTCOME_TONES = {"tests_passed": "green", "tests_failed": "red", "needs_info": "orange", "budget": "amber",
                 "deferred": "amber", "running": "blue", "ok": "green", "done": "green", "error": "red",
                 "failed": "red", "blocked": "red", "llm_error": "red", "merge_conflict": "red", "no_changes": "amber",
                 "step_limit": "amber", "no_finish": "amber", "interrupted": "amber", "max_tokens": "amber",
                 "refusal": "red", "context_window": "amber"}

CATEGORY_LABELS = {"tool_problem": "Tool Problem", "prompt_unclear": "Unclear Prompt",
                   "missing_context": "Missing Context", "slow_or_costly": "Slow Or Costly",
                   "process": "Process", "suggestion": "Suggestion", "other": "Other"}
CATEGORY_TONES = {"tool_problem": "red", "prompt_unclear": "amber", "missing_context": "orange",
                  "slow_or_costly": "pink", "process": "indigo", "suggestion": "green", "other": "gray"}

FEEDBACK_STATUS_TONES = {"new": "blue", "clustered": "violet", "dismissed": "gray"}


def humanize(value) -> str:
    """``tests_failed`` -> ``Tests Failed``. Safe on None and on enums."""
    value = getattr(value, "value", value)
    if value is None or value == "":
        return ""
    return " ".join(w[:1].upper() + w[1:] for w in re.split(r"[_\-\s]+", str(value)) if w)


def status_label(s) -> str:
    return humanize(s)


def status_tone(s) -> str:
    return STATUS_TONES.get(getattr(s, "value", s), "gray")


def role_label(r) -> str:
    return ROLE_LABELS.get(r, humanize(r))


def role_tone(r) -> str:
    return ROLE_TONES.get(r, "gray")


def run_outcome(run: dict) -> str:
    """The outcome key for a run row: its recorded outcome, or ``running`` while it is still going."""
    if run.get("status") == "running" and not run.get("outcome"):
        return "running"
    return run.get("outcome") or run.get("status") or ""


def run_active(run: dict) -> bool:
    return run_outcome(run) == "running"


def outcome_label(o) -> str:
    """Accepts an outcome key or a run row."""
    if isinstance(o, dict):
        o = run_outcome(o)
    return OUTCOME_LABELS.get(o, humanize(o))


def outcome_tone(o) -> str:
    if isinstance(o, dict):
        o = run_outcome(o)
    return OUTCOME_TONES.get(o, "gray")


def category_label(c) -> str:
    return CATEGORY_LABELS.get(c, humanize(c))


def category_tone(c) -> str:
    return CATEGORY_TONES.get(c, "gray")


def feedback_status_tone(s) -> str:
    return FEEDBACK_STATUS_TONES.get(s, "gray")


def actor_label(actor: str) -> str:
    """``agent:implement:r_1`` -> ``Implementer``; ``human:ben`` -> ``ben``; ``orchestrator`` -> ``Orchestrator``."""
    if not actor:
        return ""
    head, _, rest = actor.partition(":")
    if head == "agent":
        return role_label(rest.partition(":")[0])
    if head == "human":
        return rest
    return humanize(actor)


def actor_tone(actor: str) -> str:
    head, _, rest = (actor or "").partition(":")
    if head == "agent":
        return role_tone(rest.partition(":")[0])
    return {"human": "blue"}.get(head, "gray")


def summarize(text: str | None, limit: int = 160) -> str:
    """One plain-text line from agent prose: markdown noise dropped, first sentence(s) kept, truncated."""
    if not text:
        return ""
    keep = []
    in_code = False
    for line in str(text).splitlines():
        s = line.strip()
        if s.startswith("```"):
            in_code = not in_code
            continue
        if in_code or not s or set(s) <= set("-=*_#|> "):
            continue
        s = re.sub(r"^(#{1,6}|[-*+>]|\d+[.)])\s+", "", s)
        s = re.sub(r"[*_`]+", "", s)
        s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
        keep.append(s)
        if sum(len(k) for k in keep) >= limit:
            break
    out = " ".join(keep)
    m = re.match(r"(.{20,}?[.!?])(\s|$)", out)
    if m and len(m.group(1)) <= limit:
        out = m.group(1)
    if len(out) > limit:
        out = out[: limit - 1].rstrip() + "…"
    return out


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def ago(ts: str | None, now: datetime | None = None) -> str:
    """Relative time: ``just now``, ``5m ago``, ``3h ago``, ``2d ago``, else the date."""
    d = _parse(ts)
    if not d:
        return str(ts or "")
    secs = int(((now or datetime.now(UTC)) - d).total_seconds())
    if secs < 45:
        return "just now"
    if secs < 3600:
        return f"{max(secs // 60, 1)}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    if secs < 7 * 86400:
        return f"{secs // 86400}d ago"
    return d.strftime("%b %-d, %Y")


def duration(start: str | None, end: str | None = None) -> str:
    a, b = _parse(start), _parse(end) or datetime.now(UTC)
    if not a:
        return ""
    secs = max(int((b - a).total_seconds()), 0)
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m {secs % 60:02d}s"
    return f"{secs // 3600}h {(secs % 3600) // 60:02d}m"


def money(v) -> str:
    return f"${float(v or 0):.2f}"


def install(env) -> None:
    """Register every helper on a Jinja environment (as filters and, for the functions, globals)."""
    for fn in (humanize, status_label, status_tone, role_label, role_tone, outcome_label, outcome_tone,
               category_label, category_tone, feedback_status_tone, actor_label, actor_tone, summarize, ago,
               duration, money, run_outcome, run_active):
        env.filters[fn.__name__] = fn
        env.globals[fn.__name__] = fn
