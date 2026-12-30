import json
import pathlib
import re

import httpx
import pytest

from factory.core.config import DEFAULT_MAX_OUTPUT_TOKENS, BudgetConfig, from_dict
from factory.core.db import Db
from factory.llm.base import MeteredClient, TransientLLMError
from factory.llm.providers import openai as oai
from factory.llm.providers.anthropic import AnthropicClient
from factory.llm.providers.fake import FakeLLM, text
from factory.llm.providers.openai import OpenAIClient
from factory.llm.registry import get_client
from factory.llm.types import Message, ProviderBlock, TextBlock, ToolCall, ToolResult, ToolSpec, Usage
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


def _reply(cls, model, body, **kw):
    """A client whose server always answers `body`, and the list of request bodies it received."""
    sent = []
    t = httpx.MockTransport(lambda r: sent.append(json.loads(r.content)) or httpx.Response(200, json=body))
    return cls(model, "k", client=httpx.Client(transport=t), **kw), sent


THINKING = [{"type": "thinking", "thinking": "", "signature": "c2ln"},
            {"type": "redacted_thinking", "data": "b3BhcXVl"},
            {"type": "text", "text": "reading"},
            {"type": "thinking", "thinking": "a note", "signature": "c2lnMg=="},
            {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "a"}}]


def test_anthropic_thinking_blocks_go_back_unchanged_and_in_order():
    c, sent = _reply(AnthropicClient, "claude-sonnet-5-5", {
        "content": THINKING, "stop_reason": "tool_use", "usage": {"input_tokens": 1, "output_tokens": 1}})
    msgs = [Message.user("q")]
    msgs.append(c.complete(system="s", messages=msgs, tools=[SPEC]).message)
    assert msgs[1].text == "reading" and len(msgs[1].tool_calls) == 1
    msgs.append(Message("tool", [ToolResult("t1", "contents")]))
    for _ in range(2):  # and again on every later step
        c.complete(system="s", messages=msgs, tools=[SPEC])
        assert sent[-1]["messages"][1] == {"role": "assistant", "content": THINKING}


def test_provider_blocks_stay_with_their_provider_and_out_of_transcripts():
    m = Message("assistant", [ProviderBlock("anthropic", THINKING[0]), TextBlock("hi")])
    assert OpenAIClient._messages("s", [m])[1] == {"role": "assistant", "content": "hi"}
    other = Message("assistant", [ProviderBlock("other", {"type": "x"}), TextBlock("hi")])
    assert AnthropicClient._messages([other]) == [{"role": "assistant", "content": [{"type": "text", "text": "hi"}]}]
    d = m.to_dict()["content"][0]
    assert d["type"] == "ProviderBlock" and d["data"]["type"] == "thinking" and "c2ln" not in json.dumps(d)


def test_empty_replies_are_not_sent_back():
    msgs = [Message.user("q"), Message("assistant", [TextBlock(" ")]), Message.user("continue")]
    assert [m["role"] for m in AnthropicClient._messages(msgs)] == ["user", "user"]
    msgs[1] = Message("assistant", [])
    assert [m["role"] for m in OpenAIClient._messages("s", msgs)] == ["system", "user", "user"]


@pytest.mark.parametrize("raw,expected", [
    ("end_turn", "end_turn"), ("stop_sequence", "end_turn"), ("tool_use", "tool_use"), ("max_tokens", "max_tokens"),
    ("refusal", "refusal"), ("model_context_window_exceeded", "context_window"), ("something_new", "something_new")])
def test_anthropic_stop_reasons(raw, expected):
    details = {"type": "refusal", "category": "cyber", "explanation": None} if raw == "refusal" else None
    c, _ = _reply(AnthropicClient, "claude-sonnet-5-5", {"content": [], "stop_reason": raw, "stop_details": details})
    r = c.complete(system="s", messages=[Message.user("q")])
    assert r.stop_reason == expected and r.detail == ("cyber" if details else "")


@pytest.mark.parametrize("raw,msg,expected", [
    ("stop", {"content": "x"}, "end_turn"), ("tool_calls", {"content": None}, "tool_use"),
    ("length", {"content": None}, "max_tokens"), ("content_filter", {"content": ""}, "refusal"),
    ("stop", {"content": None, "refusal": "no"}, "refusal")])
def test_openai_stop_reasons(raw, msg, expected):
    c, _ = _reply(OpenAIClient, "gpt-6-luna", {"choices": [{"finish_reason": raw, "message": msg}]})
    r = c.complete(system="s", messages=[Message.user("q")])
    assert r.stop_reason == expected and r.detail == (msg.get("refusal") or "")


def test_openai_output_limit_field():
    ok = {"choices": [{"finish_reason": "stop", "message": {"content": "x"}}]}
    kw = dict(system="s", messages=[Message.user("q")], max_tokens=100)
    c, sent = _reply(OpenAIClient, "gpt-6-luna", ok)
    c.complete(**kw)
    assert sent[0]["max_completion_tokens"] == 100 and "max_tokens" not in sent[0]
    c, sent = _reply(OpenAIClient, "local", ok, base_url="http://localhost:1", max_tokens_field="max_tokens")
    c.complete(**kw)
    assert sent[0]["max_tokens"] == 100 and "max_completion_tokens" not in sent[0]
    assert c.estimate(**kw).output_tokens == 100


@pytest.mark.parametrize("model,expected", [
    ("gpt-4o", (2.5, 10.0)), ("gpt-4o-mini", (0.15, 0.60)), ("gpt-4o-2024-08-06", (2.5, 10.0)),
    ("gpt-4o-mini-2024-07-18", (0.15, 0.60)), ("gpt-6.2-sol", (2.0, 10.0)),
    # none of these may borrow the price of a listed model whose id they contain
    ("gpt-4", (20.0, 75.0)), ("gpt-4-turbo", (20.0, 75.0)), ("gpt-4o-new", (20.0, 75.0)), ("o3-mini", (20.0, 75.0)),
    ("gpt-5.5-pro", (20.0, 75.0)), ("my-mini-gpt", (20.0, 75.0)),
])
def test_openai_price_lookup(model, expected):
    p = oai.price_for(model)
    assert (p.input, p.output) == expected


def test_openai_fallback_is_the_highest_price():
    long = Usage(300_000, 10_000)
    for model, p in oai.PRICES.items():
        assert oai.FALLBACK.cost(long) >= p.cost(long) and oai.FALLBACK.cost(Usage(1, 1)) >= p.cost(Usage(1, 1)), model


def test_openai_cache_writes_are_billed_above_input():
    c, _ = _reply(OpenAIClient, "gpt-6.2-sol", {
        "choices": [{"finish_reason": "stop", "message": {"content": "x"}}],
        "usage": {"prompt_tokens": 1000, "completion_tokens": 0, "prompt_tokens_details": {"cache_write_tokens": 800}}})
    u = c.complete(system="s", messages=[Message.user("q")]).usage
    assert u.prompt_tokens == 1000 and u.cost_usd == pytest.approx((200 * 2.0 + 800 * 2.5) / 1e6)


def test_anthropic_price_does_not_leak_to_other_models():
    from factory.llm.providers import anthropic as anth
    assert anth.price_for("claude-opus-5-6").input == 4.0
    for model in ("claude-sonnet-5-9", "claude-opus-5-5-fast", "claude-sonnet-4-5-mini"):
        assert anth.price_for(model) is anth.FALLBACK, model


def test_max_output_tokens_per_role():
    base = {"targets": {"p": {"code_repo": "x", "issues_repo": "y"}}}
    cfg = from_dict({**base, "max_output_tokens": {"implement": 20000}})
    assert cfg.max_output_for("implement") == 20000 and cfg.max_output_for("triage") == DEFAULT_MAX_OUTPUT_TOKENS
    for bad in ({"implment": 20000}, {"implement": 0}, {"implement": "lots"}):
        with pytest.raises(ValueError, match="max_output_tokens"):
            from_dict({**base, "max_output_tokens": bad})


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
