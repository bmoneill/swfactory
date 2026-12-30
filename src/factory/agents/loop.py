"""Generic agent loop: call LLM -> run tools -> append results; stop on finish, step limit or budget."""
from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Callable

from ..core.config import DEFAULT_MAX_OUTPUT_TOKENS
from ..llm.base import LLMError
from ..llm.types import Message, ToolResult
from ..orchestrator.budget import DEFERRABLE, BudgetExceeded
from .tools import ToolContext, execute, specs_for

MAX_CUT_OFF = 3   # replies in a row that hit the output limit before the run gives up


@dataclass
class AgentResult:
    # finish | asked | step_limit | budget | llm_error | no_finish | stopped | max_tokens | refusal | context_window
    stop_reason: str
    summary: str = ""
    question: str = ""
    error: str = ""
    steps: int = 0
    budget_scope: str = ""   # set when stop_reason == "budget": see BudgetExceeded.scope

    @property
    def deferred(self) -> bool:
        """Stopped only because spending is paused or a daily cap is reached: the work should wait, not fail."""
        return self.stop_reason == "budget" and self.budget_scope in DEFERRABLE


def run_agent(*, llm, system: str, user_message: str, allowed: list[str], ctx: ToolContext,
              max_steps: int, record: Callable[[str, object], None], max_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
              should_stop: Callable[[], bool] | None = None) -> AgentResult:
    messages = [Message.user(user_message)]
    specs = specs_for(allowed)
    nudged, cut_off = False, 0
    record("message", messages[0].to_dict())
    for step in range(1, max_steps + 1):
        ctx.step = step
        if should_stop and should_stop():  # a user stopped the run from the UI
            record("stop", {"reason": "stopped"})
            return AgentResult("stopped", error="stopped by a user", steps=step - 1)
        try:
            resp = llm.complete(system=system, messages=messages, tools=specs, max_tokens=max_tokens)
        except BudgetExceeded as e:
            record("stop", {"reason": "budget", "scope": e.scope, "detail": str(e)})
            return AgentResult("budget", error=str(e), steps=step - 1, budget_scope=e.scope)
        except LLMError as e:
            record("stop", {"reason": "llm_error", "detail": str(e)})
            return AgentResult("llm_error", error=str(e), steps=step - 1)
        messages.append(resp.message)
        record("assistant", {**resp.message.to_dict(), "usage": vars(resp.usage), "stop_reason": resp.stop_reason})
        calls = resp.message.tool_calls
        if resp.stop_reason == "max_tokens":
            cut_off += 1
            if cut_off == MAX_CUT_OFF:
                why = (f"{cut_off} replies in a row hit the output limit of {max_tokens} tokens; "
                       f"raise {ctx.role} in [max_output_tokens]")
                record("stop", {"reason": "max_tokens", "detail": why})
                return AgentResult("max_tokens", error=why, steps=step)
            note = f"Your reply was cut off at the output limit of {max_tokens} tokens. "
            if calls:  # the last call may be incomplete, and later ones may be missing: run none of them
                note += "None of its tool calls were run. Make smaller calls, e.g. write a long file in several parts."
                messages.append(Message("tool", [ToolResult(c.id, note, True) for c in calls]))
            else:
                messages.append(Message.user(note + "Continue in smaller steps, using your tools."))
            record("nudge", {"reason": "max_tokens"})
            continue
        cut_off = 0
        if resp.stop_reason not in ("end_turn", "tool_use"):  # refusal, context_window, or one we don't know
            known = resp.stop_reason in ("refusal", "context_window")
            why = f"the model stopped early: {resp.stop_reason}" + (f" ({resp.detail})" if resp.detail else "")
            record("stop", {"reason": resp.stop_reason if known else "llm_error", "detail": why})
            return AgentResult(resp.stop_reason if known else "llm_error", error=why, steps=step)
        if not calls:
            if nudged:
                return AgentResult("no_finish", summary=resp.message.text, steps=step)
            nudged = True
            messages.append(Message.user("Continue using your tools, and call `finish` when you are done."))
            record("nudge", {})
            continue
        results = []
        try:
            for c in calls:
                out, is_err = execute(c.name, c.arguments, ctx, allowed)
                record("tool", {"name": c.name, "arguments": c.arguments, "output": out, "is_error": is_err})
                results.append(ToolResult(c.id, out, is_err, ctx.take_images()))
                if ctx.done:
                    break
        except BudgetExceeded as e:
            record("stop", {"reason": "budget", "scope": e.scope, "detail": str(e)})
            return AgentResult("budget", error=str(e), steps=step, budget_scope=e.scope)
        # providers require every tool_call to be answered
        for c in calls[len(results):]:
            results.append(ToolResult(c.id, "skipped: run ended", True))
        messages.append(Message("tool", results))
        if ctx.done == "finish":
            return AgentResult("finish", summary=ctx.summary, steps=step)
        if ctx.done == "asked":
            return AgentResult("asked", question=ctx.question, steps=step)
    record("stop", {"reason": "step_limit"})
    return AgentResult("step_limit", steps=max_steps)
