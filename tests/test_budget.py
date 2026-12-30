"""Budget tracking: limit validation, reservations, billed failures, pricing, and deferral when out of budget."""
import math
import threading

import httpx
import pytest

from factory.agents.loop import run_agent
from factory.agents.roles import retro, triage
from factory.agents.tools import ToolContext
from factory.core.config import BudgetConfig, from_dict
from factory.core.db import Db
from factory.core.models import Status, human
from factory.llm.base import LLMError, MeteredClient, TransientLLMError
from factory.llm.pricing import Price
from factory.llm.providers import anthropic as anth
from factory.llm.providers.anthropic import AnthropicClient
from factory.llm.types import Message, Usage
from factory.orchestrator.budget import Budget, BudgetExceeded
from factory.orchestrator.runs import process_issue
from factory.orchestrator.scheduler import Scheduler
from factory.runtime import Factory, bootstrap_repos
from factory.smoke import _seed


def budget(**kw):
    db = Db(":memory:")
    return Budget(BudgetConfig(**kw), db), db


# ---------------------------------------------------------------- limit validation

@pytest.mark.parametrize("value", ["nan", float("nan"), "inf", float("inf"), "-1", "abc", ""])
def test_set_limit_rejects_non_finite_and_negative(value):
    b, _ = budget()
    with pytest.raises(ValueError):
        b.set_limit("max_cost_per_day", value)
    assert b.limit("max_cost_per_day") == 20.0


def test_count_limits_must_be_whole():
    b, _ = budget()
    with pytest.raises(ValueError):
        b.set_limit("max_tokens_per_run", 1.5)
    b.set_limit("max_tokens_per_run", "1000")
    assert b.limit("max_tokens_per_run") == 1000 and isinstance(b.limit("max_tokens_per_run"), int)


def test_set_limits_is_all_or_nothing():
    b, _ = budget()
    with pytest.raises(ValueError):
        b.set_limits({"max_cost_per_run": "5", "max_cost_per_day": "nan"})
    assert b.limit("max_cost_per_run") == 2.0


def test_invalid_stored_override_falls_back_to_config():
    b, db = budget(max_cost_per_day=7.0)
    db.kv_set("budget.max_cost_per_day", "nan")
    db.kv_set("budget.max_tokens_per_run", "nan")
    assert b.limit("max_cost_per_day") == 7.0
    db.add_usage("r", "t", 1, 1, 999.0)
    with pytest.raises(BudgetExceeded):  # NaN never disables the cap
        b.check("t", "r2")


def test_config_rejects_bad_budget_and_prices(tmp_path):
    base = {"targets": {"p": {"code_repo": "x", "issues_repo": "y"}}}
    with pytest.raises(ValueError, match="finite"):
        from_dict({**base, "budget": {"max_cost_per_day": math.nan}})
    with pytest.raises(ValueError):
        from_dict({**base, "budget": {"max_agent_issues_per_day": 2.5}})
    with pytest.raises(ValueError):
        from_dict({**base, "prices": {"anthropic:x": [1.0]}})
    cfg = from_dict({**base, "prices": {"anthropic:x": [1, 2]}})
    assert cfg.prices["anthropic:x"] == [1.0, 2.0]


# ---------------------------------------------------------------- reservations

def test_call_that_would_cross_run_cap_is_refused():
    b, db = budget(max_cost_per_run=1.0)
    db.add_usage("r1", "t", 1, 1, 0.9)
    with pytest.raises(BudgetExceeded) as e:
        with b.reserve("t", "r1", Usage(cost_usd=0.2)):
            pass
    assert e.value.scope == "run" and not e.value.deferrable
    with b.reserve("t", "r1", Usage(cost_usd=0.05)):
        pass


def test_concurrent_reservations_cannot_overshoot_daily_cap():
    b, _ = budget(max_cost_per_day=1.0, max_cost_per_day_per_target=1.0)
    with b.reserve("t", "r1", Usage(cost_usd=0.6)):
        with pytest.raises(BudgetExceeded) as e:
            with b.reserve("t", "r2", Usage(cost_usd=0.6)):
                pass
        assert e.value.scope == "day" and e.value.deferrable
    with b.reserve("t", "r2", Usage(cost_usd=0.6)):  # released after the first call ended
        pass


def test_run_token_cap_counts_estimate():
    b, db = budget(max_tokens_per_run=1000)
    db.add_usage("r1", "t", 900, 0, 0.0)
    with pytest.raises(BudgetExceeded, match="token"):
        with b.reserve("t", "r1", Usage(input_tokens=50, output_tokens=100)):
            pass


def test_per_issue_cap_spans_runs():
    b, db = budget(max_cost_per_issue=3.0)
    r1 = db.create_run(target="p", issue_id="0001", role="implement", model="m")
    r2 = db.create_run(target="p", issue_id="0001", role="implement", model="m")
    other = db.create_run(target="p", issue_id="0002", role="implement", model="m")
    db.add_usage(r1, "p", 1, 1, 3.0)
    with pytest.raises(BudgetExceeded) as e:
        b.check("p", r2)
    assert e.value.scope == "issue"
    b.check("p", other)


def test_agent_issue_cap_is_atomic():
    b, _ = budget(max_agent_issues_per_day=3)
    results = []
    threads = [threading.Thread(target=lambda: results.append(b.take_agent_issue())) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 3


# ---------------------------------------------------------------- billed failures

def _anthropic(handler, model="claude-sonnet-5-5"):
    return AnthropicClient(model, "k", client=httpx.Client(transport=httpx.MockTransport(handler)))


def _metered(inner, b, **kw):
    return MeteredClient(inner, b, target="t", run_id="r1", sleep=lambda s: None, **kw)


def _call(m):
    return m.complete(system="s", messages=[Message.user("hello")], max_tokens=1000)


def test_lost_response_is_recorded_as_estimate():
    def handler(req):
        raise httpx.ReadTimeout("read timed out", request=req)
    b, db = budget()
    with pytest.raises(TransientLLMError):
        _call(_metered(_anthropic(handler), b, retries=2))
    t = db.run_totals("r1")
    # three attempts, each possibly billed: at least max_tokens output apiece
    assert t["tokens_out"] == 3000 and t["cost"] > 0


def test_undelivered_request_is_not_charged():
    def handler(req):
        raise httpx.ConnectError("refused", request=req)
    b, db = budget()
    with pytest.raises(TransientLLMError):
        _call(_metered(_anthropic(handler), b, retries=1))
    assert db.run_totals("r1")["cost"] == 0


def test_malformed_response_records_reported_usage_and_is_an_llm_error():
    body = {"content": [{"type": "text"}], "stop_reason": "end_turn", "usage": {"input_tokens": 10, "output_tokens": 7}}
    b, db = budget()
    m = _metered(_anthropic(lambda req: httpx.Response(200, json=body)), b)
    with pytest.raises(LLMError, match="malformed"):
        _call(m)
    assert db.run_totals("r1")["tokens_out"] == 7
    # the agent loop treats it as an LLM error instead of crashing
    ctx = ToolContext(fx=None, target="t", role="triage", run_id="r1", actor="agent:triage:r1")
    res = run_agent(llm=m, system="s", user_message="u", allowed=["finish"], ctx=ctx, max_steps=2,
                    record=lambda k, p: None)
    assert res.stop_reason == "llm_error"


def test_missing_usage_is_never_free():
    b, db = budget()
    m = _metered(_anthropic(lambda req: httpx.Response(200, json={"content": [], "stop_reason": "end_turn"})), b)
    _call(m)
    assert db.run_totals("r1")["cost"] > 0


def test_reservation_uses_provider_estimate():
    b, db = budget(max_cost_per_run=0.01)
    calls = []
    m = _metered(_anthropic(lambda req: calls.append(1) or httpx.Response(200, json={})), b)
    with pytest.raises(BudgetExceeded):  # 1000 output tokens at $10/M can't fit in $0.01
        _call(m)
    assert not calls, "the request must not be sent"


def test_price_override():
    b, db = budget()
    ok = {"content": [], "stop_reason": "end_turn", "usage": {"input_tokens": 1_000_000, "output_tokens": 0}}
    _call(_metered(_anthropic(lambda req: httpx.Response(200, json=ok)), b, price=Price(7.0, 0.0)))
    assert db.run_totals("r1")["cost"] == pytest.approx(7.0)


# ---------------------------------------------------------------- pricing

@pytest.mark.parametrize("model,expected", [
    ("claude-opus-5-5", (4.0, 20.0)), ("claude-sonnet-5-5", (2.0, 10.0)), ("claude-haiku-5-5", (0.10, 0.50)),
    ("claude-fable-5-2", (8.0, 40.0)), ("claude-opus-4-8", (5.0, 25.0)), ("claude-opus-4-1-20250805", (15.0, 75.0)),
    ("claude-sonnet-4-5-20250929", (3.0, 15.0)), ("claude-haiku-4-5", (1.0, 5.0)),
    ("claude-something-new", (10.0, 50.0)),
])
def test_anthropic_price_lookup(model, expected):
    p = anth.price_for(model)
    assert (p.input, p.output) == expected


def test_cache_tokens_and_long_prompt_tier():
    body = {"content": [], "stop_reason": "end_turn",
            "usage": {"input_tokens": 100, "output_tokens": 0, "cache_creation_input_tokens": 1000,
                      "cache_read_input_tokens": 10_000}}
    r = _anthropic(lambda req: httpx.Response(200, json=body), "claude-opus-5-5").complete(
        system="s", messages=[Message.user("q")])
    u = r.usage
    assert (u.cache_write_tokens, u.cache_read_tokens, u.prompt_tokens) == (1000, 10_000, 11_100)
    assert u.cost_usd == pytest.approx((100 * 4.0 + 1000 * 5.0 + 10_000 * 0.20) / 1e6)
    haiku = anth.price_for("claude-haiku-5-5")
    assert haiku.cost(Usage(200_000, 0)) == pytest.approx(200_000 * 0.50 / 1e6)
    assert haiku.cost(Usage(50_000, 0)) == pytest.approx(50_000 * 0.10 / 1e6)


# ---------------------------------------------------------------- deferral

@pytest.fixture
def fx(tmp_path):
    repos = tmp_path / "repos"
    cfg = from_dict({"server": {"data_dir": str(tmp_path / "d")}, "sandbox": {"kind": "local"},
                     "models": {r: "fake:default" for r in ("triage", "implement", "review", "retro")},
                     "targets": {"project": {"code_repo": str(repos / "p.git"), "issues_repo": str(repos / "pi.git")}}},
                    base_dir=tmp_path)
    bootstrap_repos(cfg)
    _seed(repos / "p.git", tmp_path)
    return Factory(cfg)


def test_no_work_starts_while_daily_budget_is_spent(fx):
    st = fx.stores["project"]
    st.create(title="proposed one", body="b", actor=human("t"))
    st.create(title="accepted one", body="b", actor=human("t"), status=Status.ACCEPTED)
    fx.budget.set_limit("max_cost_per_day", 0)
    sch = Scheduler(fx)
    assert sch.tick(wait=True) == 0
    assert st.get("0001").comments == [] and st.get("0002").status == Status.ACCEPTED
    assert process_issue(fx, "project", "0002") == "accepted"  # not claimed, not blocked
    fx.budget.set_limit("max_cost_per_day", 20)
    sch.run_until_idle()
    assert any(c.kind == "triage" for c in st.get("0001").comments)
    assert st.get("0002").status != Status.ACCEPTED


def test_deferred_triage_is_retried(fx):
    st = fx.stores["project"]
    st.create(title="proposed", body="b", actor=human("t"))
    fx.budget.set_paused(True)
    out = triage.run(fx, "project", "0001")
    assert out.result.deferred
    assert st.get("0001").comments == []
    assert fx.db.get_run(out.run_id)["outcome"] == "deferred"
    assert not fx.db.has_run("project", "0001", "triage")


def test_retro_cut_short_keeps_feedback(fx):
    fid = fx.db.add_feedback(run_id="r", role="implement", target="project", issue_id="", category="other",
                             text="tool X is confusing")
    fx.budget.set_limit("max_cost_per_run", 0)  # every call is refused for the run: a non-deferrable stop
    out = retro.run(fx)
    assert out.result.stop_reason == "budget" and not out.result.deferred
    assert [f["id"] for f in fx.db.list_feedback("new")] == [fid]


def test_controls_page_rejects_nan_and_keeps_limits(tmp_path):
    from tests.test_web import login, token
    from fastapi.testclient import TestClient
    from factory.web.app import create_app
    from factory.web.auth import hash_password
    cfg = from_dict({"server": {"data_dir": str(tmp_path / "d"), "admin_password_hash": hash_password("pw")},
                     "auth": {"two_factor": "off"}, "sandbox": {"kind": "local"},
                     "targets": {"project": {"code_repo": str(tmp_path / "c.git"), "issues_repo": str(tmp_path / "i.git")}}},
                    base_dir=tmp_path)
    bootstrap_repos(cfg)
    f = Factory(cfg)
    c = TestClient(create_app(f), follow_redirects=False)
    login(c)
    csrf = token(c.get("/controls").text)
    r = c.post("/controls/budget", data={"csrf": csrf, "max_cost_per_run": "5", "max_cost_per_day": "nan"})
    assert r.status_code == 303 and "err=" in r.headers["location"]
    assert f.budget.limit("max_cost_per_day") == 20.0 and f.budget.limit("max_cost_per_run") == 2.0
    assert "max_cost_per_issue" in c.get("/controls").text


# ---------------------------------------------------------------- prompt caching

def _loop_messages(steps):
    from factory.llm.types import TextBlock, ToolCall, ToolResult
    msgs = [Message.user("task")]
    for i in range(steps):
        msgs.append(Message("assistant", [TextBlock(f"step {i}"), ToolCall(f"c{i}", "read_file", {"path": "a"})]))
        msgs.append(Message("tool", [ToolResult(f"c{i}", f"contents {i}")]))
    return msgs


def _markers(body):
    found = [("system", i) for i, b in enumerate(body.get("system") or []) if "cache_control" in b]
    for mi, m in enumerate(body["messages"]):
        found += [(mi, bi) for bi, b in enumerate(m["content"]) if "cache_control" in b]
    return found


def test_cache_breakpoints_on_system_and_conversation_tail():
    from factory.llm.types import ToolSpec
    c = AnthropicClient("claude-sonnet-5-5", "k", client=httpx.Client(transport=httpx.MockTransport(lambda r: None)))
    tools = [ToolSpec("read_file", "read", {"type": "object", "properties": {}})]
    for steps in (0, 1, 5):
        body = c._body(system="role prompt", messages=_loop_messages(steps), tools=tools)
        last = len(body["messages"]) - 1
        assert _markers(body) == [("system", 0), (last, len(body["messages"][last]["content"]) - 1)]
        assert "cache_control" not in body["tools"][0]  # tools are covered by the system breakpoint
    # the system prefix is byte-identical from step to step, so every step can read it from cache
    a = c._body(system="role prompt", messages=_loop_messages(1), tools=tools)
    b = c._body(system="role prompt", messages=_loop_messages(4), tools=tools)
    assert (a["tools"], a["system"]) == (b["tools"], b["system"])
    assert b["messages"][:3] == [{**m, "content": [{k: v for k, v in blk.items() if k != "cache_control"}
                                                 for blk in m["content"]]} for m in a["messages"]]


def test_caching_can_be_turned_off_and_estimate_covers_cache_write():
    t = httpx.Client(transport=httpx.MockTransport(lambda r: None))
    on, off = AnthropicClient("claude-opus-5-5", "k", client=t), AnthropicClient("claude-opus-5-5", "k", client=t, cache=False)
    kw = dict(system="s" * 3000, messages=[Message.user("q")], max_tokens=100)
    assert _markers(off._body(**kw)) == []
    e_on, e_off = on.estimate(**kw), off.estimate(**kw)
    assert e_on.cache_write_tokens > 0 and e_on.input_tokens == 0
    # worst case with caching: the whole prompt is written at 1.25x the input rate
    prompt_cost_on = e_on.cost_usd - 100 * 20.0 / 1e6
    prompt_cost_off = e_off.cost_usd - 100 * 20.0 / 1e6
    assert prompt_cost_on / e_on.cache_write_tokens == pytest.approx(1.25 * prompt_cost_off / e_off.input_tokens)


def test_cached_reads_are_recorded_and_cheaper():
    resp = {"content": [], "stop_reason": "end_turn",
            "usage": {"input_tokens": 50, "output_tokens": 10, "cache_creation_input_tokens": 200,
                      "cache_read_input_tokens": 20_000}}
    b, db = budget()
    _call(_metered(_anthropic(lambda req: httpx.Response(200, json=resp)), b))
    t = db.run_totals("r1")
    assert t["tokens_in"] == 20_250  # cached tokens still count toward the run's token cap
    assert t["cost"] == pytest.approx((50 * 2.0 + 10 * 10.0 + 200 * 2.5 + 20_000 * 0.10) / 1e6)


# ---------------------------------------------------------------- failed advisory runs

def _age_runs(fx, seconds):
    from datetime import datetime, timedelta, UTC
    ts = (datetime.now(UTC) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with fx.db._c() as c:
        c.execute("UPDATE runs SET finished=? WHERE finished IS NOT NULL", (ts,))


def _broken(monkeypatch, exc):
    from factory.llm.providers import fake

    def step(*a):
        raise exc
    monkeypatch.setitem(fake.SCRIPTS, "default", lambda: fake.FakeLLM(step))


def test_failed_triage_is_retried_with_growing_delays_then_given_up(fx, monkeypatch):
    st = fx.stores["project"]
    st.create(title="proposed", body="b", actor=human("t"))
    _broken(monkeypatch, LLMError("401: no API key"))
    assert Scheduler(fx).tick(wait=True) == 1
    assert Scheduler(fx).tick(wait=True) == 0  # a restart does not start it over
    for wait in (60, 300, 1500, 7500, 37500):
        _age_runs(fx, wait - 20)
        assert Scheduler(fx).tick(wait=True) == 0
        _age_runs(fx, wait + 1)
        assert Scheduler(fx).tick(wait=True) == 1
    _age_runs(fx, 10**7)
    assert Scheduler(fx).tick(wait=True) == 0
    assert [c.kind for c in st.get("0001").comments] == ["triage"]  # the same failure is noted once
    monkeypatch.undo()
    last = fx.db.latest_run("project", "0001", "triage")
    assert "401: no API key" in last["summary"] and fx.db.request_rerun(last["id"])
    assert Scheduler(fx).tick(wait=True) == 1
    assert fx.db.has_run("project", "0001", "triage") and Scheduler(fx).tick(wait=True) == 0


def test_a_failure_that_cost_a_whole_run_is_retried_once(fx):
    fx.stores["project"].create(title="proposed", body="b", actor=human("t"))
    fx.budget.set_limit("max_cost_per_run", 0)
    for started in (1, 1, 0):
        assert Scheduler(fx).tick(wait=True) == started
        _age_runs(fx, 10**7)


@pytest.mark.parametrize("outcome", ["max_tokens", "refusal", "context_window", "some_new_reason"])
def test_any_other_outcome_is_a_failure_and_is_retried_once(fx, outcome):
    fx.stores["project"].create(title="proposed", body="b", actor=human("t"))
    sch = Scheduler(fx)
    for may_run in (True, False):
        rid = fx.db.create_run(target="project", issue_id="0001", role="triage", model="m")
        fx.db.finish_run(rid, outcome=outcome)
        assert not fx.db.has_run("project", "0001", "triage") and not sch._may_run("triage", "project", "0001")
        _age_runs(fx, 10**7)
        assert sch._may_run("triage", "project", "0001") is may_run


def test_role_that_crashes_is_recorded_and_retried(fx, monkeypatch):
    fx.stores["project"].create(title="proposed", body="b", actor=human("t"))
    _broken(monkeypatch, RuntimeError("boom"))  # inside the run
    sch = Scheduler(fx)
    assert sch.tick(wait=True) == 1
    with monkeypatch.context() as m:            # before there is a run
        m.setattr(triage, "run", lambda *a: (_ for _ in ()).throw(RuntimeError("no main branch")))
        _age_runs(fx, 61)
        assert sch.tick(wait=True) == 1
    runs = fx.db.list_runs(role="triage")
    assert [(r["status"], r["outcome"], r["summary"]) for r in runs] == [
        ("done", "error", "RuntimeError: no main branch"), ("done", "error", "RuntimeError: boom")]
    assert all(r["finished"] for r in runs)


def test_deferred_run_does_not_restart_on_every_tick(fx):
    fx.stores["project"].create(title="proposed", body="b", actor=human("t"))
    rid = fx.db.create_run(target="project", issue_id="0001", role="triage", model="m")
    fx.db.finish_run(rid, outcome="deferred")
    assert Scheduler(fx).tick(wait=True) == 0
    _age_runs(fx, 301)
    assert Scheduler(fx).tick(wait=True) == 1


def test_failed_retro_stays_due_and_waits(fx, monkeypatch):
    for n in range(10):
        fx.db.add_feedback(run_id="r", role="implement", target="project", issue_id="", category="other", text=f"t{n}")
    _broken(monkeypatch, LLMError("500"))
    sch = Scheduler(fx)
    assert sch.tick(wait=True) == 1 and fx.db.kv_get("retro.last") is None
    assert sch.retro_due() and sch.tick(wait=True) == 0
    monkeypatch.undo()
    _age_runs(fx, 61)
    assert sch.tick(wait=True) == 1 and fx.db.kv_get("retro.last") and not fx.db.list_feedback("new")


def test_restart_closes_runs_that_were_going(fx):
    st = fx.stores["project"]
    st.create(title="accepted", body="b", actor=human("t"), status=Status.ACCEPTED)
    st.transition("0001", Status.IN_PROGRESS, actor="orchestrator")
    rid = fx.db.create_run(target="project", issue_id="0001", role="implement", model="m")
    Scheduler(fx).recover()
    run = fx.db.get_run(rid)
    assert run["status"] == "done" and run["outcome"] == "interrupted" and run["finished"]
    assert st.get("0001").status == Status.BLOCKED


def test_crashed_implement_run_is_finished(fx, monkeypatch):
    st = fx.stores["project"]
    st.create(title="accepted", body="b", actor=human("t"), status=Status.ACCEPTED)
    _broken(monkeypatch, RuntimeError("boom"))
    assert process_issue(fx, "project", "0001") == "blocked"
    run = fx.db.latest_run("project", "0001", "implement")
    assert run["status"] == "done" and run["outcome"] == "error" and "boom" in run["summary"]


def test_database_from_before_reruns_is_migrated(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    Db(path)
    with sqlite3.connect(path) as c:
        c.execute("ALTER TABLE runs DROP COLUMN rerun_requested")
        c.execute("INSERT INTO runs(id,target,issue_id,role,status,outcome) VALUES('r_1','p','1','triage','done','ok')")
    assert Db(path).has_run("p", "1", "triage")
