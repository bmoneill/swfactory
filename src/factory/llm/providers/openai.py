"""OpenAI chat-completions adapter (plain HTTP; no SDK)."""
from __future__ import annotations

import json
import os

import httpx

from ..pricing import Price, estimate_body_tokens, lookup, priced
from ..registry import register
from ..types import LLMResponse, Message, TextBlock, ToolCall, ToolResult, Usage
from ._http import TIMEOUT, malformed, post_json


def _tiered(pin: float, pout: float) -> Price:
    """Prompts above 272k tokens are billed at 2 x input and 1.5 x output."""
    return Price(pin, pout, long_threshold=272_000, long_input=2 * pin, long_output=1.5 * pout)


# USD per million tokens (standard tier list prices, 2026-12, developers.openai.com/api/docs/pricing). Keys match the
# model id with or without a snapshot date. Only models that Chat Completions serves: the "-pro" models are
# Responses-only, and gpt-4, gpt-4-turbo, gpt-5 and the o-series are shut down. Cached input is billed at the full
# input rate here (no discount assumed), which errs high.
PRICES: dict[str, Price] = {
    "gpt-6.3-astra": _tiered(8.0, 40.0),
    "gpt-6.2-astra": _tiered(8.0, 40.0),
    "gpt-6.2-sol": _tiered(2.0, 10.0),
    "gpt-6.1-sol": _tiered(2.0, 10.0),
    "gpt-6.1-terra": _tiered(1.0, 5.0),
    "gpt-6-astra": _tiered(10.0, 50.0),
    "gpt-6-sol": _tiered(2.0, 10.0),
    "gpt-6-luna": _tiered(0.10, 0.50),
    "gpt-5.6-sol": _tiered(5.0, 30.0),
    "gpt-5.6-terra": _tiered(2.0, 12.0),
    "gpt-5.6-luna": _tiered(0.20, 1.20),
    "gpt-5.5": _tiered(5.0, 30.0),
    "gpt-5.4": _tiered(2.5, 15.0),
    "gpt-5.4-mini": Price(0.75, 4.5),
    "gpt-5.4-nano": Price(0.20, 1.25),
    "gpt-5.2": Price(1.75, 14.0),
    "gpt-5.1": Price(1.25, 10.0),
    "gpt-4.1": Price(2.0, 8.0),
    "gpt-4.1-mini": Price(0.40, 1.60),
    "gpt-4o": Price(2.5, 10.0),
    "gpt-4o-mini": Price(0.15, 0.60),
}
# Unknown model: at least as expensive as anything above, long prompts included, so the budget errs high.
FALLBACK = Price(20.0, 75.0)

_STOP = {None: "end_turn", "stop": "end_turn", "tool_calls": "tool_use", "length": "max_tokens",
         "content_filter": "refusal"}


def price_for(model: str) -> Price:
    return lookup(PRICES, model, FALLBACK, "openai")


def estimate_cost(model: str, tin: int, tout: int) -> float:
    return price_for(model).cost(Usage(tin, tout))


class OpenAIClient:
    def __init__(self, model: str, api_key: str | None = None, base_url: str = "https://api.openai.com",
                 client: httpx.Client | None = None, max_tokens_field: str = "max_completion_tokens"):
        """Reasoning models reject the older `max_tokens`. Some OpenAI-compatible servers know only that one: pass it
        as `max_tokens_field` together with their `base_url`."""
        self.model = model
        self.max_tokens_field = max_tokens_field
        self.price = price_for(model)
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY", "")
        self.base_url = base_url
        self.http = client or httpx.Client(timeout=TIMEOUT)

    @staticmethod
    def _messages(system: str, messages: list[Message]) -> list[dict]:
        out = [{"role": "system", "content": system}]
        for m in messages:
            if m.role == "tool":
                results = [b for b in m.content if isinstance(b, ToolResult)]
                out += [{"role": "tool", "tool_call_id": b.tool_call_id, "content": b.content} for b in results]
                # tool messages are text-only here: images go in a user message right after the tool results
                parts = [p for b in results for i in b.images for p in (
                    {"type": "text", "text": f"Image returned by tool call {b.tool_call_id}:"},
                    {"type": "image_url", "image_url": {"url": f"data:{i.media_type};base64,{i.data}"}})]
                if parts:
                    out.append({"role": "user", "content": parts})
            elif m.role == "assistant":
                msg: dict = {"role": "assistant", "content": m.text or None}
                if m.tool_calls:
                    msg["tool_calls"] = [{"id": c.id, "type": "function",
                                          "function": {"name": c.name, "arguments": json.dumps(c.arguments)}}
                                         for c in m.tool_calls]
                if m.text or m.tool_calls:  # an empty reply (all reasoning, or cut off) can't be sent back
                    out.append(msg)
            else:
                out.append({"role": "user", "content": m.text})
        return out

    def _body(self, *, system, messages, tools=(), max_tokens=4096, temperature=None) -> dict:
        body = {"model": self.model, self.max_tokens_field: max_tokens, "messages": self._messages(system, messages)}
        if tools:
            body["tools"] = [{"type": "function", "function": {"name": t.name, "description": t.description,
                                                               "parameters": t.json_schema}} for t in tools]
        if temperature is not None:
            body["temperature"] = temperature
        return body

    def _estimate_body(self, body: dict) -> Usage:
        # worst case: the whole prompt is a cache write, billed at 1.25 x the input rate from gpt-5.6 on
        return priced(Usage(0, body[self.max_tokens_field], cache_write_tokens=estimate_body_tokens(body),
                            estimated=True), self.price)

    def estimate(self, **kw) -> Usage:
        """Upper-bound usage of one call, used to reserve budget before sending it."""
        return self._estimate_body(self._body(**kw))

    def complete(self, **kw) -> LLMResponse:
        body = self._body(**kw)
        d = post_json(self.http, f"{self.base_url}/v1/chat/completions", body,
                      {"Authorization": f"Bearer {self.api_key}"}, lambda: self._estimate_body(body))
        u = d.get("usage") or {}
        try:  # prompt_tokens already includes any cached and cache-write tokens
            written = int((u.get("prompt_tokens_details") or {}).get("cache_write_tokens") or 0)
            usage = priced(Usage(int(u.get("prompt_tokens") or 0) - written, int(u.get("completion_tokens") or 0),
                                 cache_write_tokens=written), self.price)
        except (AttributeError, TypeError, ValueError) as e:
            raise malformed("usage", e, self._estimate_body(body)) from e
        if not u:  # billed but unreported: never count it as free
            usage = self._estimate_body(body)
        try:
            choice = d["choices"][0]
            msg = choice["message"]
            content = [TextBlock(msg["content"])] if msg.get("content") else []
            for c in msg.get("tool_calls") or []:
                try:
                    args = json.loads(c["function"]["arguments"] or "{}")
                except json.JSONDecodeError:
                    args = {}
                content.append(ToolCall(c["id"], c["function"]["name"], args))
        except (KeyError, IndexError, TypeError) as e:
            raise malformed("choices", e, usage) from e
        stop, refusal = choice.get("finish_reason"), msg.get("refusal") or ""
        stop = "refusal" if refusal else _STOP.get(stop, stop)
        return LLMResponse(Message("assistant", content), stop, usage, refusal)


register("openai", lambda model: OpenAIClient(model))
