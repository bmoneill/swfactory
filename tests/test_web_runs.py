import re

import pytest
from fastapi.testclient import TestClient

from factory.core.config import from_dict
from factory.runtime import Factory, bootstrap_repos
from factory.web import run_view as rv
from factory.web.app import create_app
from factory.web.auth import hash_password

RAW_IDS = ("tests_failed", "tests_passed", "in_progress", "tool_problem", "needs_info", "run_tests", "read_file",
           "write_file", "apply_patch", "run_command")


@pytest.fixture
def client(tmp_path):
    cfg = from_dict({"server": {"data_dir": str(tmp_path / "d"), "admin_password_hash": hash_password("pw")},
                     "sandbox": {"kind": "local"},
                     "targets": {"project": {"code_repo": str(tmp_path / "c.git"), "issues_repo": str(tmp_path / "i.git")}}},
                    base_dir=tmp_path)
    bootstrap_repos(cfg)
    fx = Factory(cfg)
    c = TestClient(create_app(fx), follow_redirects=False)
    c.fx = fx
    return c


def login(c):
    t = re.search(r'name="csrf" value="([^"]+)"', c.get("/login").text).group(1)
    return c.post("/login", data={"username": "admin", "password": "pw", "csrf": t})


def visible(html: str) -> str:
    """Page text with attribute values, <style> and <script> removed: what a person could read."""
    html = re.sub(r"<(style|script)\b.*?</\1>", "", html, flags=re.S)
    return re.sub(r"<[^>]+>", " ", html)


def seed_finished(fx, role="implement", outcome="tests_failed"):
    db = fx.db
    rid = db.create_run(target="project", issue_id="1", role=role, model="fake:x", prompt_path="prompts/implement.md",
                        prompt_version="3", release_sha="abc1234", branch="agent/1")
    db.add_step(rid, 1, "context", {"max_chars": 100, "layers": [{"layer": "issue", "chars": 40}]})
    db.add_step(rid, 2, "system", {"prompt": "prompts/implement.md", "version": 3, "text": "SECRET-SYSTEM-PROMPT-TEXT"})
    db.add_step(rid, 3, "message", {"role": "user", "content": [{"type": "TextBlock", "text": "Please do the thing."}]})
    db.add_step(rid, 4, "assistant", {"role": "assistant", "usage": {"input_tokens": 10, "output_tokens": 5},
                                      "content": [{"type": "TextBlock", "text": "I will read the file first. Then edit it."},
                                                  {"type": "ToolCall", "id": "1", "name": "read_file", "arguments": {}}]})
    db.add_step(rid, 5, "tool", {"name": "read_file", "arguments": {"path": "src/calc.py"},
                                 "output": "RAW-FILE-OUTPUT def add(a, b): return a + b", "is_error": False})
    db.add_step(rid, 6, "tool", {"name": "run_tests", "arguments": {}, "output": "FAILED (failures=1)", "is_error": True})
    db.add_usage(rid, "project", 1200, 300, 0.0123)
    db.finish_run(rid, outcome=outcome, summary="Added the widget", head_sha="deadbeef", test_output="FAILED test_x")
    return rid


# ---------------------------------------------------------------- step view models
def test_tool_step_is_one_liner_with_raw_folded():
    v = rv.step_view({"idx": 5, "kind": "tool", "created": "x", "payload": {
        "name": "read_file", "arguments": {"path": "src/calc.py", "start": 1, "end": 20}, "output": "line1\nline2"}})
    assert v.title == "Ran Read File" and v.id == "step-5" and v.tone == "teal"
    assert "src/calc.py" in v.summary and "1-20" in v.summary
    assert v.result == "line1 line2"
    assert [s.label for s in v.sections] == ["Arguments", "Output"]
    assert "_" not in v.title + v.summary + v.result


def test_tool_error_and_empty_output():
    v = rv.step_view({"idx": 1, "kind": "tool", "payload": {"name": "run_command", "arguments": {"command": "ls -la"},
                                                             "output": "", "is_error": True}})
    assert v.title == "Run Command failed" and v.tone == "red" and v.summary == "ls -la"
    assert v.result == "No output"


def test_friendly_tool_titles():
    t = lambda name: rv.step_view({"idx": 1, "kind": "tool", "payload": {"name": name, "arguments": {}, "output": "x"}}).title  # noqa: E731
    assert t("finish") == "Finished the run" and t("run_tests") == "Ran the tests" and t("list_dir") == "Ran List Dir"


def test_search_args_summary():
    assert "TODO" in rv.args_summary("search", {"pattern": "TODO", "path": "src"})
    assert rv.args_summary("run_tests", {}) == ""
    assert rv.args_summary("finish", {"summary": "All done."}) == "All done."


def test_assistant_step_summarizes_text_and_hides_tool_call_only_turns():
    v = rv.step_view({"idx": 2, "kind": "assistant", "payload": {"content": [
        {"type": "TextBlock", "text": "## Plan\n\nI will read the file first. Then I will edit it."}], "usage": {
        "input_tokens": 12000, "output_tokens": 40}}})
    assert v.title == "Agent said" and v.summary == "Plan I will read the file first."
    assert v.sections and v.sections[0].text.startswith("## Plan") and not v.quiet
    assert v.result == "12k tokens in, 40 out"
    q = rv.step_view({"idx": 3, "kind": "assistant", "payload": {"content": [
        {"type": "ToolCall", "id": "1", "name": "write_file", "arguments": {}}]}})
    assert q.quiet and q.summary == "Calling Write File" and not q.sections


def test_system_and_message_and_context_steps():
    s = rv.step_view({"idx": 1, "kind": "system", "payload": {"prompt": "prompts/implement.md", "version": 2, "text": "LONG"}})
    assert s.title == "Instructions given to the agent" and s.quiet and "Implement" in s.summary
    assert s.sections[0].text == "LONG" and "LONG" not in s.summary
    m = rv.step_view({"idx": 2, "kind": "message", "payload": {"role": "user", "content": [
        {"type": "TextBlock", "text": "Do it."}]}})
    assert m.title == "Task given to the agent" and m.quiet and "Do it." not in m.summary and m.sections[0].text == "Do it."
    c = rv.step_view({"idx": 3, "kind": "context", "payload": {"layers": [{"chars": 10}, {"chars": 20}]}})
    assert "2 sources" in c.summary


def test_stop_nudge_and_unknown_steps():
    assert rv.step_view({"idx": 1, "kind": "stop", "payload": {"reason": "step_limit"}}).title == "Stopped: step limit reached"
    assert rv.step_view({"idx": 1, "kind": "stop", "payload": {"reason": "weird_thing"}}).title == "Stopped: Weird Thing"
    assert rv.step_view({"idx": 1, "kind": "nudge", "payload": {}}).quiet
    u = rv.step_view({"idx": 4, "kind": "some_new_kind", "payload": {"a": 1}})
    assert u.title == "Some New Kind" and u.sections[0].label == "Raw data" and '"a": 1' in u.sections[0].text
    assert rv.step_view({"idx": 5, "kind": "tool", "payload": None}).title == "Ran Tool"  # malformed payloads do not crash


def test_feed_is_latest_first_and_fmt_num():
    steps = [{"idx": i, "kind": "nudge", "payload": {}} for i in (1, 2, 3)]
    assert [v.id for v in rv.steps_feed(steps)] == ["step-3", "step-2", "step-1"]
    assert (rv.fmt_num(999), rv.fmt_num(12345), rv.fmt_num(2_500_000), rv.fmt_num(None)) == ("999", "12.3k", "2.5M", "0")


# ---------------------------------------------------------------- pages
def test_pages_require_login(client):
    rid = seed_finished(client.fx)
    for path in ("/runs", "/runs/live/list", f"/runs/{rid}", f"/runs/{rid}/live"):
        r = client.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/login", path


def test_runs_list_finished_run(client):
    login(client)
    rid = seed_finished(client.fx)
    html = client.get("/runs").text
    assert f'href="/runs/{rid}"' in html and '/issues/project/1"' in html
    assert "Added the widget" in html and "Implementer" in html and "Tests Failed" in html
    assert 'class="ellipsis"' not in html and "data-live-src" not in html
    text = visible(html)
    assert "tests_failed" not in text and "implement " not in text
    assert "1,500 tokens" in text and "$0.01" in text


def test_runs_list_running_run_is_live_and_filterable(client):
    login(client)
    seed_finished(client.fx)
    client.fx.db.create_run(target="project", issue_id="2", role="retro", model="fake:x")
    html = client.get("/runs").text
    assert 'data-live-src="/runs/live/list"' in html and "ellipsis" in html and "Retro run" in html
    only = client.get("/runs?role=retro").text
    assert "Retro run" in only and "Added the widget" not in only and 'data-live-src="/runs/live/list?role=retro"' in only
    assert "Added the widget" in client.get("/runs?state=tests_failed").text
    assert "No runs match" in client.get("/runs?role=triage").text
    frag = client.get("/runs/live/list")
    assert frag.status_code == 200 and "<html" not in frag.text and "x-live-done" not in frag.headers


def test_runs_list_live_done_when_nothing_running(client):
    login(client)
    seed_finished(client.fx)
    r = client.get("/runs/live/list")
    assert r.status_code == 200 and r.headers["x-live-done"] == "1" and "Added the widget" in r.text


def test_run_detail_finished(client):
    login(client)
    rid = seed_finished(client.fx)
    r = client.get(f"/runs/{rid}")
    html = r.text
    assert r.status_code == 200 and "Implementer Run" in html and "Tests Failed" in html
    assert 'href="/issues/project/1"' in html and "data-live-src" not in html and 'class="ellipsis"' not in html
    assert "Added the widget" in html and "1,200 in, 300 out" in html and "$0.01" in html and "fake:x" in html
    assert "Ran Read File" in html and "Run Tests failed" in html and "src/calc.py" in html
    assert 'id="step-5"' in html and 'id="run-tests"' in html and 'id="run-meta"' in html
    # raw output only inside folded details
    assert "SECRET-SYSTEM-PROMPT-TEXT" in html and "RAW-FILE-OUTPUT" in html
    text = visible(html)
    for raw in RAW_IDS:
        if raw in ("tests_failed",):
            continue
        assert raw not in re.sub(r'<details.*?</details>', "", html, flags=re.S), raw
    assert "tests_failed" not in text
    # latest first
    assert html.index('id="step-6"') < html.index('id="step-5"') < html.index('id="step-2"')
    assert "Show test output" in html and "FAILED test_x" in html and "Run details" in html


def test_run_detail_running_is_live(client):
    login(client)
    rid = client.fx.db.create_run(target="project", issue_id="1", role="implement", model="fake:x")
    client.fx.db.add_step(rid, 1, "tool", {"name": "list_dir", "arguments": {"path": "."}, "output": "a.py", "is_error": False})
    r = client.get(f"/runs/{rid}")
    assert f'data-live-src="/runs/{rid}/live"' in r.text and "ellipsis" in r.text and "Working" in r.text
    assert "Ran List Dir" in r.text
    frag = client.get(f"/runs/{rid}/live")
    assert frag.status_code == 200 and "x-live-done" not in frag.headers and "<html" not in frag.text
    assert "Working" in frag.text and "Ran List Dir" in frag.text
    client.fx.db.finish_run(rid, outcome="tests_passed", summary="ok")
    done = client.get(f"/runs/{rid}/live")
    assert done.headers["x-live-done"] == "1" and "Working" not in done.text and "Tests Passed" in done.text


def test_run_detail_long_summary_is_folded_and_unknown_run_404(client):
    login(client)
    rid = seed_finished(client.fx)
    long = "First sentence of the summary. " + "More detail here. " * 40
    client.fx.db.finish_run(rid, outcome="tests_passed", summary=long)
    html = client.get(f"/runs/{rid}").text
    assert "Show full text" in html and 'id="run-summary"' in html and "Tests Passed" in html
    assert client.get("/runs/nope").status_code == 404 and client.get("/runs/nope/live").status_code == 404


def test_agent_text_is_escaped(client):
    login(client)
    rid = client.fx.db.create_run(target="project", issue_id="1", role="implement", model="fake:x")
    client.fx.db.add_step(rid, 1, "tool", {"name": "run_command", "arguments": {"command": "<script>alert(1)</script>"},
                                           "output": "<img src=x onerror=alert(1)>", "is_error": False})
    client.fx.db.finish_run(rid, outcome="ok", summary="<b>bold</b>")
    html = client.get(f"/runs/{rid}").text
    assert "<script>alert(1)</script>" not in html and "<img src=x" not in html and "<b>bold</b>" not in html


def test_artifacts_listed_with_unchanged_links(client):
    login(client)
    rid = seed_finished(client.fx)
    client.fx.db.add_artifact(rid, "shot.png", 123, "ff")
    client.fx.db.add_artifact(rid, "notes.txt", 7, "ee")
    html = client.get(f"/runs/{rid}").text
    assert f'href="/runs/{rid}/artifacts/shot.png"' in html and f'<img src="/runs/{rid}/artifacts/shot.png"' in html
    assert f'href="/runs/{rid}/artifacts/notes.txt"' in html and f'src="/runs/{rid}/artifacts/notes.txt"' not in html


def test_failed_triage_can_be_run_again_from_the_issue_page(client):
    from factory.core.models import human
    db = client.fx.db
    client.fx.stores["project"].create(title="t", body="b", actor=human("ben"))
    login(client)
    rid = db.create_run(target="project", issue_id="0001", role="triage", model="fake:x")
    db.finish_run(rid, outcome="llm_error", summary="401: no API key")
    html = client.get("/issues/project/0001").text
    assert f'action="/runs/{rid}/rerun"' in html and "401: no API key" in html and "Model Error" in html
    assert client.post(f"/runs/{rid}/rerun", data={"csrf": "wrong"}).status_code == 403
    assert db.failed_runs("project", "0001", "triage")
    csrf = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    assert client.post("/runs/nope/rerun", data={"csrf": csrf}).status_code == 404
    r = client.post(f"/runs/{rid}/rerun", data={"csrf": csrf})
    assert r.status_code == 303 and r.headers["location"].startswith("/issues/project/0001?msg=")
    assert not db.failed_runs("project", "0001", "triage")
    page = client.get("/issues/project/0001/live/runs")
    assert "Starting again shortly" in page.text and "/rerun" not in page.text and "x-live-done" not in page.headers
    done = db.create_run(target="project", issue_id="0001", role="triage", model="fake:x")
    db.finish_run(done, outcome="ok", summary="fine")
    page = client.get("/issues/project/0001/live/runs")
    assert "Starting again" not in page.text and "/rerun" not in page.text and page.headers["x-live-done"] == "1"
    assert not db.request_rerun(done)
