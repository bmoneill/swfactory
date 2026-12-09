"""LLMClient protocol, error types and the metering wrapper."""
from __future__ import annotations

import time
from typing import Protocol
from collections.abc import Callable, Sequence

from .pricing import priced
from .types import LLMResponse, Message, ToolSpec, Usage


class LLMError(Exception):
    """`usage` is set when the failed request may still have been billed (real or upper-bound estimate)."""

    def __init__(self, message: str = "", usage: Usage | None = None):
        super().__init__(message)
        self.usage = usage


class TransientLLMError(LLMError):
    """Rate limit / 5xx / network: safe to retry."""


class LLMClient(Protocol):
    def complete(self, *, system: str, messages: list[Message], tools: Sequence[ToolSpec] = (),
                 max_tokens: int = 4096, temperature: float | None = None) -> LLMResponse: ...


class MeteredClient:
    """Reserves budget before every call, retries transient failures with backoff, and records usage, including
    for failed calls the provider may still have billed. `price` (from `[prices]` in config) overrides the
    provider's own price table."""

    def __init__(self, inner: LLMClient, budget, *, target: str, run_id: str, retries: int = 3,
                 sleep: Callable[[float], None] = time.sleep, price=None):
        self.inner, self.budget, self.target, self.run_id = inner, budget, target, run_id
        self.retries, self.sleep, self.price = retries, sleep, price

    def _priced(self, u: Usage) -> Usage:
        return u if self.price is None else priced(u, self.price)

    def _estimate(self, kw: dict) -> Usage:
        est = getattr(self.inner, "estimate", None)
        return self._priced(est(**kw)) if est else Usage(estimated=True)

    def complete(self, **kw) -> LLMResponse:
        estimate = self._estimate(kw)
        delay = 1.0
        for attempt in range(self.retries + 1):
            with self.budget.reserve(self.target, self.run_id, estimate):  # raises BudgetExceeded
                try:
                    resp = self.inner.complete(**kw)
                except LLMError as e:
                    if e.usage is not None:  # the provider may have billed this attempt
                        self.budget.record(self.run_id, self.target, self._priced(e.usage))
                    if not isinstance(e, TransientLLMError) or attempt == self.retries:
                        raise
                else:
                    self.budget.record(self.run_id, self.target, self._priced(resp.usage))
                    return resp
            self.sleep(delay)
            delay *= 2
        raise AssertionError("unreachable")
