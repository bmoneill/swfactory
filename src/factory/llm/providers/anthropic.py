"""Anthropic Messages API adapter (plain HTTP; no SDK)."""
from __future__ import annotations

import os

import httpx

from ..pricing import Price, estimate_body_tokens, lookup, priced
from ..registry import register
from ..types import LLMResponse, Message, ProviderBlock, TextBlock, ToolCall, ToolResult, Usage
from ._http import TIMEOUT, malformed, post_json

# USD per million tokens (first-party API list prices, 2026-12, platform.claude.com/docs/en/about-claude/pricing).
# Keys match the model id with or without a snapshot date. Cache writes default to 1.25 x input (5-minute TTL),
# cache reads to 0.1 x input unless listed.
PRICES: dict[str, Price] = {
    "claude-fable-5-2": Price(8.0, 40.0, cache_read=0.20),
    "claude-mythos-5-2": Price(8.0, 40.0, cache_read=0.20),
    "claude-fable-5-1": Price(10.0, 50.0, cache_read=0.25),
    "claude-mythos-5-1": Price(10.0, 50.0, cache_read=0.25),
    "claude-fable-5": Price(10.0, 50.0),
    "claude-mythos-5": Price(10.0, 50.0),
    "claude-opus-5-6": Price(4.0, 20.0, cache_read=0.20),
    "claude-opus-5-5": Price(4.0, 20.0, cache_read=0.20),
    "claude-opus-5": Price(5.0, 25.0),
    "claude-opus-4-8": Price(5.0, 25.0),
    "claude-opus-4-7": Price(5.0, 25.0),
    "claude-opus-4-6": Price(5.0, 25.0),
    "claude-opus-4-5": Price(5.0, 25.0),
    "claude-opus-4-1": Price(15.0, 75.0),
    "claude-opus-4": Price(15.0, 75.0),
    "claude-sonnet-5-6": Price(2.0, 10.0, cache_read=0.10),
    "claude-sonnet-5-5": Price(2.0, 10.0, cache_read=0.10),
    "claude-sonnet-5": Price(2.0, 10.0),
    "claude-sonnet-4-6": Price(3.0, 15.0),
    "claude-sonnet-4-5": Price(3.0, 15.0),
    "claude-sonnet-4": Price(3.0, 15.0),
    "claude-haiku-5-5": Price(0.10, 0.50, long_threshold=100_000, long_input=0.50, long_output=2.50),
    "claude-haiku-4-5": Price(1.0, 5.0),
}
# Unknown model: at least as expensive as anything above that is still served (Opus 4 and 4.1 are retired), so the
# budget errs high.
FALLBACK = Price(10.0, 50.0)

# Prompt caching (5-minute TTL). Two explicit breakpoints, the pattern for agent loops:
#  1. the end of the system prompt: tools render before it, so tools + system (role prompt, project knowledge,
#     run parameters) are one stable prefix, shared by every step of a run and by runs of the same role;
#  2. the last block of the newest message: each step re-reads the whole conversation so far from cache and
#     writes only what it appended. A step appends about 3 positions, well inside the 20-block lookback.
# Prefixes shorter than the model's minimum (512-4096 tokens) are silently not cached; that costs nothing.
CACHE = {"type": "ephemeral"}


_STOP = {None: "end_turn", "stop_sequence": "end_turn", "model_context_window_exceeded": "context_window"}


def _result_content(r: ToolResult):
    """Tool results are plain strings, or a list of text + image blocks when the tool returned images."""
    if not r.images:
        return r.content
    return [{"type": "text", "text": r.content or "(image)"},
            *({"type": "image", "source": {"type": "base64", "media_type": i.media_type, "data": i.data}}
              for i in r.images)]


def price_for(model: str) -> Price:
    return lookup(PRICES, model, FALLBACK, "anthropic")


def estimate_cost(model: str, tin: int, tout: int) -> float:
    return price_for(model).cost(Usage(tin, tout))


class AnthropicClient:
    def __init__(self, model: str, api_key: str | None = None, base_url: str = "https://api.anthropic.com",
                 client: httpx.Client | None = None, cache: bool = True):
        self.model = model
        self.cache = cache
        self.price = price_for(model)
        self.api_key = api_key or os.environ.get("ANTHROPIC_API_KEY", "")
        self.base_url = base_url
        self.http = client or httpx.Client(timeout=TIMEOUT)

    @staticmethod
    def _messages(messages: list[Message]) -> list[dict]:
        out = []
        for m in messages:
            if m.role == "tool":
                blocks = [{"type": "tool_result", "tool_use_id": b.tool_call_id, "content": _result_content(b),
                           "is_error": b.is_error} for b in m.content if isinstance(b, ToolResult)]
                out.append({"role": "user", "content": blocks})
                continue
            blocks = []
            for b in m.content:
                if isinstance(b, TextBlock) and b.text.strip():  # the API rejects blank text
                    blocks.append({"type": "text", "text": b.text})
                elif isinstance(b, ToolCall):
                    blocks.append({"type": "tool_use", "id": b.id, "name": b.name, "input": b.arguments})
                elif isinstance(b, ProviderBlock) and b.provider == "anthropic":
                    blocks.append(b.data)
            if blocks:  # ... and a message without content
                out.append({"role": m.role, "content": blocks})
        return out

    def _body(self, *, system, messages, tools=(), max_tokens=4096, temperature=None) -> dict:
        msgs = self._messages(messages)
        body = {"model": self.model, "max_tokens": max_tokens, "messages": msgs}
        if system:
            body["system"] = [{"type": "text", "text": system, **({"cache_control": CACHE} if self.cache else {})}]
        if tools:
            body["tools"] = [{"name": t.name, "description": t.description, "input_schema": t.json_schema}
                             for t in tools]
        if temperature is not None:
            body["temperature"] = temperature
        if self.cache and msgs and msgs[-1]["role"] == "user":  # thinking blocks can't carry the marker
            msgs[-1]["content"][-1]["cache_control"] = CACHE
        return body

    def _estimate_body(self, body: dict) -> Usage:
        prompt = estimate_body_tokens(body)
        # worst case with caching on: the whole prompt is a cache write (1.25 x the input rate)
        u = (Usage(0, body["max_tokens"], cache_write_tokens=prompt, estimated=True) if self.cache
             else Usage(prompt, body["max_tokens"], estimated=True))
        return priced(u, self.price)

    def estimate(self, **kw) -> Usage:
        """Upper-bound usage of one call, used to reserve budget before sending it."""
        return self._estimate_body(self._body(**kw))

    def _usage(self, d: dict) -> Usage:
        u = d.get("usage") or {}
        return priced(Usage(int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0),
                            cache_write_tokens=int(u.get("cache_creation_input_tokens") or 0),
                            cache_read_tokens=int(u.get("cache_read_input_tokens") or 0)), self.price)

    def complete(self, **kw) -> LLMResponse:
        body = self._body(**kw)
        d = post_json(self.http, f"{self.base_url}/v1/messages", body,
                      {"x-api-key": self.api_key, "anthropic-version": "2023-06-01"},
                      lambda: self._estimate_body(body))
        try:
            usage = self._usage(d)
        except (TypeError, ValueError) as e:
            raise malformed("usage", e, self._estimate_body(body)) from e
        if not d.get("usage"):  # billed but unreported: never count it as free
            usage = self._estimate_body(body)
        try:
            content = []
            for b in d.get("content") or []:
                if b["type"] == "text":
                    content.append(TextBlock(b["text"]))
                elif b["type"] == "tool_use":
                    content.append(ToolCall(b["id"], b["name"], b["input"]))
                else:  # thinking, redacted_thinking: the model needs them back, signature included
                    content.append(ProviderBlock("anthropic", b))
        except (KeyError, TypeError) as e:
            raise malformed("content", e, usage) from e
        stop = d.get("stop_reason")
        why = d.get("stop_details") or {}  # only set for a refusal
        return LLMResponse(Message("assistant", content), _STOP.get(stop, stop), usage,
                           ": ".join(str(why[k]) for k in ("category", "explanation") if why.get(k)))


register("anthropic", lambda model: AnthropicClient(model))
