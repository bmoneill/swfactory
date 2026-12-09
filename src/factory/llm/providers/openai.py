"""OpenAI chat-completions adapter (plain HTTP; no SDK)."""
from __future__ import annotations

import json
import os

import httpx

from ..pricing import Price, estimate_body_tokens, priced, unpriced
from ..registry import register
from ..types import LLMResponse, Message, TextBlock, ToolCall, ToolResult, Usage
from ._http import malformed, post_json

# USD per million tokens, matched by substring in this order. Rough figures: these are not checked against a
# current price list, so set [prices] in factory.toml for the models you use. Cached input is billed at the
# full input rate here (no discount assumed), which errs high.
PRICES: list[tuple[str, Price]] = [("mini", Price(0.4, 1.6)), ("gpt", Price(2.5, 10.0))]
# Unknown model (e.g. reasoning-model families): priced high on purpose.
FALLBACK = Price(15.0, 60.0)


def price_for(model: str) -> Price:
    for key, price in PRICES:
        if key in model:
            return price
    return unpriced(f"openai:{model}", FALLBACK)


def estimate_cost(model: str, tin: int, tout: int) -> float:
    return price_for(model).cost(Usage(tin, tout))


class OpenAIClient:
    def __init__(self, model: str, api_key: str | None = None, base_url: str = "https://api.openai.com",
                 client: httpx.Client | None = None):
        self.model = model
        self.price = price_for(model)
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY", "")
        self.base_url = base_url
        self.http = client or httpx.Client(timeout=300)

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
                out.append(msg)
            else:
                out.append({"role": "user", "content": m.text})
        return out

    def _body(self, *, system, messages, tools=(), max_tokens=4096, temperature=None) -> dict:
        body = {"model": self.model, "max_tokens": max_tokens, "messages": self._messages(system, messages)}
        if tools:
            body["tools"] = [{"type": "function", "function": {"name": t.name, "description": t.description,
                                                               "parameters": t.json_schema}} for t in tools]
        if temperature is not None:
            body["temperature"] = temperature
        return body

    def _estimate_body(self, body: dict) -> Usage:
        return priced(Usage(estimate_body_tokens(body), body["max_tokens"], estimated=True), self.price)

    def estimate(self, **kw) -> Usage:
        """Upper-bound usage of one call, used to reserve budget before sending it."""
        return self._estimate_body(self._body(**kw))

    def complete(self, **kw) -> LLMResponse:
        body = self._body(**kw)
        d = post_json(self.http, f"{self.base_url}/v1/chat/completions", body,
                      {"Authorization": f"Bearer {self.api_key}"}, lambda: self._estimate_body(body))
        u = d.get("usage") or {}
        try:  # prompt_tokens already includes any cached tokens
            usage = priced(Usage(int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)), self.price)
        except (TypeError, ValueError) as e:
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
        stop = {"tool_calls": "tool_use", "length": "max_tokens"}.get(choice.get("finish_reason"), "end_turn")
        return LLMResponse(Message("assistant", content), stop, usage)


register("openai", lambda model: OpenAIClient(model))
