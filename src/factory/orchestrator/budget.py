"""Budget enforcement and kill switch. PROTECTED PATH.

Spending is reserved before every LLM call, not just checked: a call goes ahead only if what has been
spent, plus what calls already in flight may still spend, plus this call's upper-bound estimate, stays
within every limit. Concurrent workers therefore cannot overshoot a cap together, and no single call can
take a run, issue, target or day past its limit.
"""
from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from dataclasses import dataclass, fields

from ..core.config import BudgetConfig, budget_value
from ..core.db import Db

log = logging.getLogger("factory.budget")

LIMITS = tuple(f.name for f in fields(BudgetConfig))
_KINDS = {f.name: type(f.default) for f in fields(BudgetConfig)}

# Scopes that clear by themselves (resume, or a new day): the work should wait, not fail.
DEFERRABLE = frozenset({"paused", "day", "target"})


class BudgetExceeded(Exception):
    """`scope`: paused | day | target (wait and retry later) or run | issue (this work is out of budget)."""

    def __init__(self, message: str, scope: str):
        super().__init__(message)
        self.scope = scope

    @property
    def deferrable(self) -> bool:
        return self.scope in DEFERRABLE


@dataclass
class _Hold:
    target: str
    run_id: str
    issue: tuple[str, str] | None
    cost: float
    tokens: int


class Budget:
    def __init__(self, cfg: BudgetConfig, db: Db):
        self.cfg, self.db = cfg, db
        self._lock = threading.Lock()
        self._holds: list[_Hold] = []

    # ---- limits (overridable at runtime from the Controls page; stored in kv)
    def limit(self, name: str) -> float:
        base = getattr(self.cfg, name)
        v = self.db.kv_get(f"budget.{name}")
        if v is None:
            return base
        try:
            return budget_value(name, v, _KINDS[name])
        except ValueError:
            log.error("ignoring invalid stored budget override %s=%r; using the configured %r", name, v, base)
            return base

    def set_limit(self, name: str, value) -> None:
        self.set_limits({name: value})

    def set_limits(self, values: dict) -> None:
        """Validate every value first, then store them all; nothing is stored if any value is invalid."""
        clean = {}
        for name, value in values.items():
            if name not in _KINDS:
                raise KeyError(name)
            clean[name] = budget_value(name, value, _KINDS[name])
        for name, v in clean.items():
            self.db.kv_set(f"budget.{name}", str(v))

    @property
    def paused(self) -> bool:
        return self.db.kv_get("paused", "0") == "1"

    def set_paused(self, paused: bool) -> None:
        self.db.kv_set("paused", "1" if paused else "0")

    # ---- checks
    def _held(self, pred) -> tuple[float, int]:
        hs = [h for h in self._holds if pred(h)]
        return sum(h.cost for h in hs), sum(h.tokens for h in hs)

    def _check(self, target: str, run_id: str | None, cost: float, tokens: int) -> None:
        """Raise if spent + in flight + (cost, tokens) would breach a limit. Caller holds self._lock."""
        if self.paused:
            raise BudgetExceeded("orchestrator is paused (kill switch)", "paused")

        def over(spent: float, held: float, lim: float, what: str, scope: str, unit: str = "$") -> None:
            if spent + held >= lim or spent + held + (tokens if unit == "tok" else cost) > lim:
                fmt = (lambda x: f"{x:,.0f} tokens") if unit == "tok" else (lambda x: f"${x:.2f}")
                nxt = tokens if unit == "tok" else cost
                raise BudgetExceeded(f"{what} limit {fmt(lim)} reached: {fmt(spent)} spent, {fmt(held)} in flight, "
                                     f"next call up to {fmt(nxt)}", scope)

        over(self.db.cost_today(), self._held(lambda h: True)[0], self.limit("max_cost_per_day"), "daily cost", "day")
        over(self.db.cost_today(target), self._held(lambda h: h.target == target)[0],
             self.limit("max_cost_per_day_per_target"), f"daily cost for target {target}", "target")
        if run_id:
            t = self.db.run_totals(run_id)
            hc, ht = self._held(lambda h: h.run_id == run_id)
            over(t["cost"], hc, self.limit("max_cost_per_run"), "run cost", "run")
            over(t["tokens_in"] + t["tokens_out"], ht, self.limit("max_tokens_per_run"), "run token", "run", "tok")
            issue = self._issue(run_id)
            if issue:
                over(self.db.issue_cost(*issue), self._held(lambda h: h.issue == issue)[0],
                     self.limit("max_cost_per_issue"), f"cost for issue {issue[0]}/{issue[1]}", "issue")

    def _issue(self, run_id: str) -> tuple[str, str] | None:
        r = self.db.run_issue(run_id)
        return r if r and r[1] else None

    def check(self, target: str, run_id: str | None = None) -> None:
        with self._lock:
            self._check(target, run_id, 0.0, 0)

    def blocked(self, target: str) -> BudgetExceeded | None:
        """Why no new work should start for `target` right now (paused / daily caps), or None."""
        try:
            self.check(target)
        except BudgetExceeded as e:
            return e
        return None

    @contextmanager
    def reserve(self, target: str, run_id: str, estimate):
        """Hold `estimate` (a Usage upper bound) against every limit for the duration of one call."""
        hold = _Hold(target, run_id, self._issue(run_id) if run_id else None,
                     float(estimate.cost_usd), int(estimate.total_tokens))
        with self._lock:
            self._check(target, run_id, hold.cost, hold.tokens)
            self._holds.append(hold)
        try:
            yield
        finally:
            with self._lock:
                self._holds.remove(hold)

    def record(self, run_id: str, target: str, usage) -> None:
        self.db.add_usage(run_id, target, usage.prompt_tokens, usage.output_tokens, usage.cost_usd)

    # ---- other daily caps
    def take_agent_issue(self) -> bool:
        return self.db.incr_if_below("agent_issues", self.limit("max_agent_issues_per_day"))

    def feedback_allowed(self, run_id: str) -> str | None:
        """Returns a reason string if feedback is capped, else None."""
        if self.db.feedback_count(run_id=run_id) >= self.limit("max_feedback_per_run"):
            return "per-run feedback cap reached"
        if self.db.feedback_count(today_only=True) >= self.limit("max_feedback_per_day"):
            return "daily feedback cap reached"
        return None
