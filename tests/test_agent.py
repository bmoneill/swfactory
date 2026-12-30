import pytest

from factory.agents.loop import MAX_CUT_OFF, run_agent
from factory.agents.tools import ToolContext, execute
from factory.core.config import from_dict
from factory.core.models import Status
from factory.llm.providers.fake import FakeLLM, call, calls, text
from factory.runtime import Factory, bootstrap_repos
from factory.sandbox.local import LocalSandbox


@pytest.fixture
def fx(tmp_path):
    cfg = from_dict({"server": {"data_dir": str(tmp_path / "d")}, "sandbox": {"kind": "local"},
                     "targets": {"project": {"code_repo": str(tmp_path / "c.git"), "issues_repo": str(tmp_path / "i.git")}}},
                    base_dir=tmp_path)
    bootstrap_repos(cfg)
    return Factory(cfg)


def make_ctx(fx, tmp_path, role="implement"):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    fx.stores["project"].create(title="t", body="b", actor="human:ben", status=Status.ACCEPTED)
    fx.stores["project"].transition("0001", Status.IN_PROGRESS, actor="orchestrator")
    return ToolContext(fx=fx, target="project", role=role, run_id="r_1", actor=f"agent:{role}:r_1", issue_id="0001",
                       sandbox=LocalSandbox(ws), test_cmd="true")


def test_loop_finishes_and_enforces_allowlist(fx, tmp_path):
    ctx = make_ctx(fx, tmp_path, "review")
    llm = FakeLLM([call("write_file", path="a", content="x"), call("finish", summary="done")])
    rec = []
    res = run_agent(llm=llm, system="s", user_message="u", allowed=["read_file", "finish"], ctx=ctx, max_steps=5,
                    record=lambda k, p: rec.append((k, p)))
    assert res.stop_reason == "finish" and res.summary == "done"
    tool_steps = [p for k, p in rec if k == "tool"]
    assert tool_steps[0]["is_error"] and "not available" in tool_steps[0]["output"]
    assert not (tmp_path / "ws" / "a").exists()


def test_step_limit_and_no_finish(fx, tmp_path):
    ctx = make_ctx(fx, tmp_path)
    llm = FakeLLM(lambda *a: call("list_dir", path="."))
    r = run_agent(llm=llm, system="s", user_message="u", allowed=["list_dir"], ctx=ctx, max_steps=3, record=lambda *a: None)
    assert r.stop_reason == "step_limit"
    r = run_agent(llm=FakeLLM(lambda *a: text("hm")), system="s", user_message="u", allowed=["finish"], ctx=ctx,
                  max_steps=5, record=lambda *a: None)
    assert r.stop_reason == "no_finish"


def _stopped(resp, reason, detail=""):
    resp.stop_reason, resp.detail = reason, detail
    return resp


def test_cut_off_tool_calls_are_not_run(fx, tmp_path):
    ctx = make_ctx(fx, tmp_path)
    llm = FakeLLM([_stopped(calls(("write_file", {"path": "a", "content": "x"}), ("write_file", {"path": "b"})), "max_tokens"),
                   _stopped(text("thinking about"), "max_tokens"),
                   call("write_file", path="a", content="xy"), call("finish", summary="done")])
    r = run_agent(llm=llm, system="s", user_message="u", allowed=["write_file", "finish"], ctx=ctx, max_steps=9,
                  record=lambda *a: None, max_tokens=500)
    assert r.stop_reason == "finish"
    answers = llm.calls[1]["messages"][-1]  # every call is answered, and the model learns why
    assert answers.role == "tool" and len(answers.content) == 2
    assert all(b.is_error and "limit of 500 tokens" in b.content for b in answers.content)
    assert llm.calls[2]["messages"][-1].role == "user" and "cut off" in llm.calls[2]["messages"][-1].text
    assert (tmp_path / "ws" / "a").read_text() == "xy" and not (tmp_path / "ws" / "b").exists()


def test_repeated_cut_offs_end_the_run(fx, tmp_path):
    ctx, rec = make_ctx(fx, tmp_path), []
    llm = FakeLLM(lambda *a: _stopped(call("finish", summary="half a su"), "max_tokens"))
    r = run_agent(llm=llm, system="s", user_message="u", allowed=["finish"], ctx=ctx, max_steps=9,
                  record=lambda k, p: rec.append((k, p)))
    assert r.stop_reason == "max_tokens" and r.steps == len(llm.calls) == MAX_CUT_OFF
    assert "[max_output_tokens]" in r.error and rec[-1][0] == "stop" and ctx.done is None


@pytest.mark.parametrize("reason,expected", [("refusal", "refusal"), ("context_window", "context_window"),
                                             ("something_new", "llm_error")])
def test_early_stops_end_the_run_without_running_tools(fx, tmp_path, reason, expected):
    ctx = make_ctx(fx, tmp_path)
    llm = FakeLLM([_stopped(call("finish", summary="done"), reason, "why")])
    r = run_agent(llm=llm, system="s", user_message="u", allowed=["finish"], ctx=ctx, max_steps=5, record=lambda *a: None)
    assert r.stop_reason == expected and r.error == f"the model stopped early: {reason} (why)" and ctx.done is None


def test_role_output_limit_reaches_the_model(fx, monkeypatch):
    from factory.agents.context import Context
    from factory.agents.roles.base import execute_role
    seen = []

    class Llm:
        def complete(self, **kw):
            seen.append(kw["max_tokens"])
            return call("finish", summary="done")
    monkeypatch.setattr(fx, "llm", lambda *a: Llm())
    fx.cfg.max_output_tokens["review"] = 1234
    for role in ("review", "triage"):
        execute_role(fx, role=role, target="project", issue_id=None, root=None, context=Context({}, "u", {}))
    assert seen == [1234, 16_000]


def test_sandbox_blocks_escape_and_git(fx, tmp_path):
    ctx = make_ctx(fx, tmp_path)
    out, err = execute("read_file", {"path": "../../etc/passwd"}, ctx, ["read_file"])
    assert err and "escapes" in out
    out, err = execute("write_file", {"path": ".git/hooks/x", "content": "x"}, ctx, ["write_file"])
    assert err


def test_ask_question_moves_to_needs_info(fx, tmp_path):
    ctx = make_ctx(fx, tmp_path)
    r = run_agent(llm=FakeLLM([call("ask_question", text="which db?")]), system="s", user_message="u",
                  allowed=["ask_question"], ctx=ctx, max_steps=3, record=lambda *a: None)
    assert r.stop_reason == "asked"
    i = fx.stores["project"].get("0001")
    assert i.status == Status.NEEDS_INFO and i.comments[-1].kind == "question"


def test_create_issue_always_proposed_and_capped(fx, tmp_path):
    ctx = make_ctx(fx, tmp_path)
    out, err = execute("create_issue", {"title": "found", "body": "b"}, ctx, ["create_issue"])
    assert not err and fx.stores["project"].get("0002").status == Status.PROPOSED
    out, err = execute("create_issue", {"title": "x", "body": "b", "target": "other"}, ctx, ["create_issue"])
    assert err
    fx.budget.set_limit("max_agent_issues_per_day", 1)
    out, err = execute("create_issue", {"title": "again", "body": "b"}, ctx, ["create_issue"])
    assert "cap" in out


def test_feedback_dedup_and_caps(fx, tmp_path):
    ctx = make_ctx(fx, tmp_path)
    a = {"category": "tool_problem", "text": "same thing"}
    assert "recorded" in execute("give_feedback", a, ctx, ["give_feedback"])[0]
    assert "duplicate" in execute("give_feedback", a, ctx, ["give_feedback"])[0]
    fx.budget.set_limit("max_feedback_per_run", 1)
    assert "cap" in execute("give_feedback", {"category": "other", "text": "second"}, ctx, ["give_feedback"])[0]


def test_local_sandbox_requires_opt_in(tmp_path, monkeypatch):
    from factory.sandbox.base import SandboxError
    monkeypatch.delenv("FACTORY_ALLOW_UNSAFE")
    with pytest.raises(SandboxError):
        LocalSandbox(tmp_path)


def test_every_agent_tool_leaves_gates_closed(fx, tmp_path):
    """No tool call can move the issue to accepted/merged."""
    from factory.agents.tools import TOOLS
    ctx = make_ctx(fx, tmp_path)
    for name in TOOLS:
        if name in ("ask_question", "finish"):
            continue
        execute(name, {"title": "t", "body": "b", "text": "x", "category": "other", "path": ".", "pattern": "x",
                       "command": "true", "old_text": "a", "new_text": "b", "content": "c", "feedback_ids": [1],
                       "reason": "r", "summary": "s"}, ctx, list(TOOLS))
    for i in fx.stores["project"].list():
        assert i.status not in (Status.ACCEPTED, Status.MERGED) or i.origin.startswith("human:")


def test_loop_stops_when_requested(fx, tmp_path):
    ctx = make_ctx(fx, tmp_path)
    llm = FakeLLM([call("list_files", path="."), call("finish", summary="done")])
    rec, calls = [], [0]

    def should_stop():
        calls[0] += 1
        return calls[0] > 1  # allow the first step, stop before the second

    res = run_agent(llm=llm, system="s", user_message="u", allowed=["list_files", "finish"], ctx=ctx, max_steps=5,
                    record=lambda k, p: rec.append((k, p)), should_stop=should_stop)
    assert res.stop_reason == "stopped" and res.steps == 1
    assert ("stop", {"reason": "stopped"}) in rec
