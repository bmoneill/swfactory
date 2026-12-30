"""Event hooks: payloads, matching, isolation from the store and orchestrator, and config validation."""
import json
import stat

import pytest

from factory.core.config import from_dict
from factory.core.db import Db
from factory.core.events import EventBus, HookConfig, is_attention, matches
from factory.core.models import Status
from factory.issues.store import IssueStore


def script(tmp_path, body, name="hook.sh"):
    p = tmp_path / name
    p.write_text("#!/bin/sh\n" + body)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


def hook(cmd, on=("attention",), **kw):
    return HookConfig(name="h", on=list(on), command=[cmd], **kw)


@pytest.fixture
def out(tmp_path):
    return tmp_path / "out.jsonl"


def test_store_emits_one_event_per_commit_with_title(tmp_path, out):
    events = []
    s = IssueStore(tmp_path / "i", None, "project", on_event=events.append)
    i = s.create(title="Fix login", body="secret body text", actor="human:ben", status=Status.ACCEPTED)
    s.transition(i.id, Status.IN_PROGRESS, actor="orchestrator")
    s.comment(i.id, author="orchestrator", body="note", kind="summary")
    assert [e["event"] for e in events] == ["issue.created", "issue.transition", "issue.comment"]
    assert all(e["title"] == "Fix login" and e["issue"] == i.id and e["target"] == "project" for e in events)
    assert events[1]["from"] == "accepted" and events[1]["to"] == "in_progress"
    assert events[2]["kind"] == "summary"
    assert "secret body text" not in json.dumps(events) and "note" not in json.dumps(events)


def test_listener_failure_does_not_fail_the_write(tmp_path):
    def boom(e):
        raise RuntimeError("listener broke")
    s = IssueStore(tmp_path / "i", None, "project", on_event=boom)
    i = s.create(title="t", body="b", actor="human:ben")
    assert s.get(i.id).status == Status.PROPOSED


def test_attention_and_matching():
    created = {"event": "issue.created", "to": "proposed"}
    assert is_attention(created) and is_attention({"event": "issue.transition", "to": "in_review"})
    assert not is_attention({"event": "issue.transition", "to": "in_progress"})
    assert not is_attention({"event": "issue.comment", "kind": "plan"})
    assert is_attention({"event": "budget.cap_hit"})
    e = {**created, "attention": True}
    assert matches(hook("x", on=["attention"]), e)
    assert matches(hook("x", on=["to:proposed"]), e)
    assert not matches(hook("x", on=["to:merged"]), e)
    assert not matches(hook("x", on=["issue.comment"]), e)
    assert matches(hook("x", on=["issue.comment"]), {"event": "test"})  # test events reach every hook


def test_delivery_payload_on_stdin_and_record(tmp_path, out):
    db = Db(":memory:")
    bus = EventBus([hook(script(tmp_path, f"cat >> {out}"))], db, public_url="https://f.example/")
    bus.emit({"event": "issue.transition", "target": "project", "issue": "0007", "title": "T $(x); `y`", "to": "needs_info"})
    bus.drain()
    got = json.loads(out.read_text())
    assert got["title"] == "T $(x); `y`" and got["attention"] is True
    assert got["url"] == "https://f.example/issues/project/0007" and got["time"].endswith("Z")
    rows = db.list_hook_deliveries()
    assert rows[0]["status"] == "ok" and rows[0]["issue"] == "0007"


def test_non_matching_event_runs_nothing(tmp_path, out):
    bus = EventBus([hook(script(tmp_path, f"cat >> {out}"))])
    bus.emit({"event": "issue.transition", "to": "in_progress", "issue": "1"})
    bus.drain()
    assert not out.exists()


def test_failure_timeout_and_missing_command_are_recorded_not_raised(tmp_path):
    db = Db(":memory:")
    bus = EventBus([], db)
    ev = {"event": "test", "issue": "1"}
    assert bus.deliver(hook(script(tmp_path, "echo oops >&2; exit 3")), ev) == "failed"
    assert bus.deliver(hook(script(tmp_path, "sleep 30"), timeout_seconds=0.3), ev) == "timeout"
    assert bus.deliver(hook(str(tmp_path / "missing")), ev) == "error"
    st = [r["status"] for r in db.list_hook_deliveries()]
    assert sorted(st) == ["error", "failed", "timeout"]
    assert any("oops" in r["detail"] for r in db.list_hook_deliveries())


def test_slow_hook_does_not_block_emit(tmp_path):
    import time
    bus = EventBus([hook(script(tmp_path, "sleep 5"), timeout_seconds=1)])
    t = time.monotonic()
    for _ in range(5):
        bus.emit({"event": "issue.transition", "to": "blocked", "issue": "1"})
    assert time.monotonic() - t < 0.5


def test_drain_gives_up_after_its_timeout(tmp_path):
    import time
    bus = EventBus([hook(script(tmp_path, "sleep 5"), timeout_seconds=1)])
    assert bus.drain(0.1) is True          # nothing queued
    bus.emit({"event": "issue.transition", "to": "blocked", "issue": "1"})
    t = time.monotonic()
    assert bus.drain(0.1) is False and time.monotonic() - t < 0.9
    assert bus.drain(10) is True


def test_command_is_argv_not_shell(tmp_path, out):
    bus = EventBus([HookConfig(name="h", on=["attention"], command=["echo", "a;touch " + str(out)])])
    bus.deliver(bus.hooks[0], {"event": "test"})
    assert not out.exists()


def test_env_is_minimal_and_resolved(tmp_path, out, monkeypatch):
    monkeypatch.setenv("SECRET_NOT_FOR_HOOKS", "leak")
    monkeypatch.setenv("NOTIFY_URL", "https://hook.example")
    h = hook(script(tmp_path, f'echo "$SECRET_NOT_FOR_HOOKS|$WEBHOOK_URL|$PLAIN" > {out}'),
             env={"WEBHOOK_URL": "$NOTIFY_URL", "PLAIN": "x"})
    EventBus([]).deliver(h, {"event": "test"})
    assert out.read_text().strip() == "|https://hook.example|x"


def test_no_hooks_starts_no_thread():
    bus = EventBus([])
    bus.emit({"event": "issue.transition", "to": "blocked"})
    assert bus._thread is None


def cfg(hooks):
    return from_dict({"targets": {"p": {"code_repo": "c", "issues_repo": "i"}}, "hooks": hooks})


def test_config_loads_and_validates():
    ok = {"name": "n", "on": ["attention", "to:merged", "budget.cap_hit"], "command": ["/bin/true"]}
    assert cfg([ok]).hooks[0].timeout_seconds == 10.0
    assert cfg([]).hooks == []
    for bad in ({**ok, "on": []}, {**ok, "on": ["nope"]}, {**ok, "on": ["to:bogus"]}, {**ok, "command": []},
                {**ok, "command": "notify.sh"}, {**ok, "name": ""}, {**ok, "timeout_seconds": 0},
                {**ok, "timeout_seconds": 9999}, {**ok, "env": {"A": 1}}, {**ok, "extra": 1}):
        with pytest.raises(ValueError):
            cfg([bad])
    with pytest.raises(ValueError, match="duplicate"):
        cfg([ok, ok])


def test_events_module_does_not_import_agent_code():
    import ast

    import factory.core.events as ev
    mods = set()
    for n in ast.walk(ast.parse(open(ev.__file__).read())):
        if isinstance(n, ast.Import):
            mods |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            mods.add(("." * n.level) + (n.module or ""))
    assert not [m for m in mods if "agents" in m or "web" in m or "orchestrator" in m]


def test_scheduler_announces_cap_once_per_edge(tmp_path):
    from factory.orchestrator.budget import BudgetExceeded
    from factory.orchestrator.scheduler import Scheduler

    class Fx:
        events = type("E", (), {"emitted": [], "emit": lambda self, e: self.emitted.append(e)})()
        cfg = type("C", (), {"orchestrator": type("O", (), {"workers": 1})()})()
    s = Scheduler(Fx())
    cap = BudgetExceeded("daily cap", "day")
    s._announce_cap("p", cap)
    s._announce_cap("p", cap)
    assert len(Fx.events.emitted) == 1 and Fx.events.emitted[0]["event"] == "budget.cap_hit"
    s._announce_cap("p", BudgetExceeded("paused", "paused"))   # human pause: silent, and clears the edge
    s._announce_cap("p", cap)
    assert len(Fx.events.emitted) == 2
    s.stop()


def test_controls_page_lists_hooks_and_test_button_delivers(tmp_path):
    import re

    from fastapi.testclient import TestClient

    from factory.runtime import Factory, bootstrap_repos
    from factory.web.app import create_app
    from factory.web.auth import hash_password
    out = tmp_path / "got.jsonl"
    c = from_dict({"server": {"data_dir": str(tmp_path / "d"), "admin_password_hash": hash_password("pw")},
                   "sandbox": {"kind": "local"},
                   "targets": {"project": {"code_repo": str(tmp_path / "c.git"), "issues_repo": str(tmp_path / "i.git")}},
                   "hooks": [{"name": "notify", "on": ["attention"], "command": [script(tmp_path, f"cat >> {out}; echo >> {out}")]}]},
                  base_dir=tmp_path)
    bootstrap_repos(c)
    fx = Factory(c)
    client = TestClient(create_app(fx), follow_redirects=False)
    tok = re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text).group(1)
    client.post("/login", data={"username": "admin", "password": "pw", "csrf": tok})
    page = client.get("/controls")
    assert "Event hooks" in page.text and "notify" in page.text
    tok = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    assert client.post("/controls/hook-test", data={"csrf": tok}).status_code == 303
    fx.events.drain()
    assert json.loads(out.read_text().splitlines()[0])["event"] == "test"
    assert "ok" in client.get("/controls").text
    fx.stores["project"].create(title="Real one", body="b", actor="human:admin")  # wired end to end
    fx.events.drain()
    assert json.loads(out.read_text().splitlines()[-1])["title"] == "Real one"
