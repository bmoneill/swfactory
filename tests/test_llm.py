import json
import pathlib
import re

import httpx
import pytest

from factory.core.config import BudgetConfig
from factory.core.db import Db
from factory.llm.base import MeteredClient, TransientLLMError
from factory.llm.providers.anthropic import AnthropicClient
from factory.llm.providers.fake import FakeLLM, call, text
from factory.llm.providers.openai import OpenAIClient
from factory.llm.registry import get_client
from factory.llm.types import Message, ToolCall, ToolResult, ToolSpec, Usage
from factory.orchestrator.budget import Budget, BudgetExceeded

SPEC = ToolSpec("read_file", "read", {"type": "object", "properties": {"path": {"type": "string"}}})


def test_anthropic_translation():
    seen = {}

    def handler(req: httpx.Request):
        seen["body"] = json.loads(req.content)
        seen["key"] = req.headers["x-api-key"]
        return httpx.Response(200, json={"content": [{"type": "text", "text": "hi"},
                                                      {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "a"}}],
                                         "stop_reason": "tool_use", "usage": {"input_tokens": 10, "output_tokens": 5}})
    c = AnthropicClient("claude-sonnet-5-5", "k", client=httpx.Client(transport=httpx.MockTransport(handler)))
    msgs = [Message.user("q"), Message("assistant", [ToolCall("t0", "read_file", {"path": "x"})]),
            Message("tool", [ToolResult("t0", "contents")])]
    r = c.complete(system="sys", messages=msgs, tools=[SPEC])
    assert seen["key"] == "k" and seen["body"]["system"][0]["text"] == "sys"
    assert seen["body"]["messages"][2]["content"][0]["type"] == "tool_result"
    assert r.stop_reason == "tool_use" and r.message.tool_calls[0].arguments == {"path": "a"}
    assert r.usage.input_tokens == 10 and r.usage.cost_usd > 0


def test_openai_translation():
    def handler(req):
        body = json.loads(req.content)
        assert body["messages"][0]["role"] == "system" and body["tools"][0]["function"]["name"] == "read_file"
        return httpx.Response(200, json={"choices": [{"finish_reason": "tool_calls", "message": {
            "content": None, "tool_calls": [{"id": "c1", "type": "function",
                                             "function": {"name": "read_file", "arguments": "{\"path\": \"a\"}"}}]}}],
                                         "usage": {"prompt_tokens": 3, "completion_tokens": 2}})
    c = OpenAIClient("gpt-x", "k", client=httpx.Client(transport=httpx.MockTransport(handler)))
    r = c.complete(system="s", messages=[Message.user("q")], tools=[SPEC])
    assert r.stop_reason == "tool_use" and r.message.tool_calls[0].name == "read_file"


def test_rate_limit_is_transient():
    c = AnthropicClient("m", "k", client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(429))))
    with pytest.raises(TransientLLMError):
        c.complete(system="s", messages=[Message.user("q")])


def test_registry():
    assert isinstance(get_client("fake:whatever"), FakeLLM)
    with pytest.raises(ValueError):
        get_client("nope:model")
    with pytest.raises(ValueError):
        get_client("nocolon")


def test_metered_retries_and_records():
    db = Db(":memory:")
    budget = Budget(BudgetConfig(), db)
    attempts = []

    class Flaky:
        def complete(self, **kw):
            attempts.append(1)
            if len(attempts) < 3:
                raise TransientLLMError("429")
            r = text("ok")
            r.usage = Usage(100, 50, 0.25)
            return r
    sleeps = []
    m = MeteredClient(Flaky(), budget, target="t", run_id="r1", sleep=sleeps.append)
    m.complete(system="s", messages=[])
    assert len(attempts) == 3 and sleeps == [1.0, 2.0]
    assert db.run_totals("r1")["cost"] == 0.25


def test_budget_blocks_and_kill_switch():
    db = Db(":memory:")
    b = Budget(BudgetConfig(max_cost_per_run=1.0), db)
    db.add_usage("r1", "t", 1, 1, 1.5)
    with pytest.raises(BudgetExceeded):
        b.check("t", "r1")
    b.check("t", "r2")
    b.set_paused(True)
    with pytest.raises(BudgetExceeded):
        b.check("t", "r2")


def test_no_provider_sdk_imports_outside_llm_providers():
    root = pathlib.Path(__file__).parent.parent / "src" / "factory"
    bad = re.compile(r"^\s*(import|from)\s+(anthropic|openai)\b", re.M)
    for p in root.rglob("*.py"):
        if "llm/providers" in str(p):
            continue
        assert not bad.search(p.read_text()), p
