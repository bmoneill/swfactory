"""Scripted LLM for offline tests and the smoke run."""
from __future__ import annotations

import itertools
from collections.abc import Callable, Sequence
from dataclasses import replace

from ..registry import register
from ..types import LLMResponse, Message, TextBlock, ToolCall, Usage

_ids = itertools.count(1)


def _usage(system: str, messages: list[Message], out: Message) -> Usage:
    tin = (len(system) + sum(len(str(m.to_dict())) for m in messages)) // 4
    return Usage(tin, len(str(out.to_dict())) // 4, 0.0)


def text(s: str) -> LLMResponse:
    return LLMResponse(Message("assistant", [TextBlock(s)]), "end_turn")


def calls(*specs: tuple[str, dict]) -> LLMResponse:
    return LLMResponse(Message("assistant", [ToolCall(f"call_{next(_ids)}", n, a) for n, a in specs]), "tool_use")


def call(name: str, **args) -> LLMResponse:
    return calls((name, args))


class FakeLLM:
    """`script` is a list of LLMResponse (or callables taking (system, messages, tools)), or a callable
    returning the next response. Calls are recorded on `.calls`."""

    def __init__(self, script: Sequence | Callable):
        self.script = script
        self._i = 0
        self.calls: list[dict] = []

    def complete(self, *, system, messages, tools=(), max_tokens=4096, temperature=None) -> LLMResponse:
        self.calls.append({"system": system, "messages": list(messages), "tools": list(tools)})
        if callable(self.script):
            item = self.script
        else:
            if self._i >= len(self.script):
                raise AssertionError("FakeLLM script exhausted")
            item = self.script[self._i]
            self._i += 1
        resp = item(system, messages, tools) if callable(item) else item
        if resp.usage.input_tokens == 0 and resp.usage.output_tokens == 0:
            resp = replace(resp, usage=_usage(system, messages, resp.message))
        return resp


# name -> zero-arg factory returning an LLMClient, used by "fake:<name>"
SCRIPTS: dict[str, Callable[[], FakeLLM]] = {}


def _default() -> FakeLLM:
    return FakeLLM(lambda *a: call("finish", summary="fake run: nothing to do"))


def _ctor(name: str) -> FakeLLM:
    return SCRIPTS.get(name, _default)()


register("fake", _ctor)
