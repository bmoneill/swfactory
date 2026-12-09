import re

import pytest
from fastapi.testclient import TestClient

from factory.core.config import from_dict
from factory.core.models import ORCHESTRATOR, Status, agent, human
from factory.runtime import Factory, bootstrap_repos
from factory.web import issue_view
from factory.web.app import create_app
from factory.web.auth import hash_password

RAW_IDS = ("in_progress", "in_review", "tests_failed", "tests_passed", "needs_info", "changes_requested", "tool_problem",
           "merge_failure")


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
    t = re.search(r'name="csrf" value="([^"]+)"', c.get("/login").text).group(1)
    c.post("/login", data={"username": "admin", "password": "pw", "csrf": t})
    return c


def visible_text(html: str) -> str:
    """Page text outside tags/attributes (class names, hrefs and ids may legitimately contain identifiers)."""
    return re.sub(r"<[^>]+>", " ", re.sub(r"<(script|style)\b.*?</\1>", "", html, flags=re.S))


def seed(c):
    """Issue 0001: created accepted, picked up by the orchestrator, with a plan and a merge failure on record."""
    store = c.fx.stores["project"]
    issue = store.create(title="Fix the <b>thing</b>", body="line one\n  indented line two", actor=human("admin"),
                         status=Status.ACCEPTED)
    store.transition(issue.id, Status.IN_PROGRESS, actor=ORCHESTRATOR)
    store.comment(issue.id, author=agent("implement", "r_1"), kind="plan", body="Plan: change the code.\n\nStep one. Step two.")
    store.comment(issue.id, author=ORCHESTRATOR, kind="merge_failure", body="Merge failed: conflict in a.py")
    return issue.id


def add_run(c, role, outcome=None, summary="", cost=0.0):
    rid = c.fx.db.create_run(target="project", issue_id="0001", role=role, model="fake:x")
    if cost:
        c.fx.db.add_usage(rid, "project", 1, 1, cost)
    if outcome:
        c.fx.db.finish_run(rid, outcome=outcome, summary=summary)
    return rid


def test_page_renders_labels_runs_and_no_raw_identifiers(client):
    seed(client)
    long_summary = "Implemented the change and ran the tests. " + "More detail about what was done. " * 20
    done = add_run(client, "implement", "tests_failed", long_summary, cost=0.5)
    running = add_run(client, "retro")
    html = client.get("/issues/project/0001").text
    assert html.count('class="ellipsis"') >= 3  # header status chip, run row and the live timeline item
    assert "Tests Failed" in html and "In Progress" in html and "Implementer" in html and "Retro" in html
    assert f"/runs/{done}" in html and f"/runs/{running}" in html
    assert "Show full summary" in html and "Show full text" in html
    assert "$0.50" in html
    text = visible_text(html)
    for raw in RAW_IDS:
        assert raw not in text
    assert "Merge Failed" in text and "Plan" in text and "Orchestrator" in text
    assert "&lt;b&gt;thing&lt;/b&gt;" in html and "<b>thing</b>" not in html  # autoescaped
    assert "line one\n  indented line two" in html  # whitespace preserved


def test_timeline_latest_first_with_live_item_on_top(client):
    seed(client)
    add_run(client, "implement")
    html = client.get("/issues/project/0001/live/timeline").text
    order = [html.index(s) for s in ("started a run", "Merge Failed", "Plan", "In Progress", "created the issue")]
    assert order == sorted(order)
    assert "Accepted</span>" in html and "&rarr;" in html


def test_timeline_entries_reverse_history(client):
    iid = seed(client)
    store = client.fx.stores["project"]
    entries = issue_view.build_timeline(store, store.get(iid), [])
    assert [e["kind"] for e in entries] == ["comment", "comment", "transition", "create"]
    assert entries[0]["title"] == "Merge Failed" and entries[1]["title"] == "Plan"


def test_decision_comment_not_duplicated_by_transition_reason(client):
    store = client.fx.stores["project"]
    i = store.create(title="t", body="b", actor=human("admin"))
    store.comment(i.id, author=human("admin"), body="not a bug", kind="decision")
    store.transition(i.id, Status.REJECTED, actor=human("admin"), reason="not a bug")
    entries = issue_view.build_timeline(store, store.get(i.id), [])
    assert [e["kind"] for e in entries] == ["transition", "create"]
    assert entries[0]["reason"]["summary"] == "not a bug"


def test_fragment_routes_and_live_done_header(client):
    seed(client)
    running = add_run(client, "implement")
    for part in ("header", "timeline", "runs"):
        r = client.get(f"/issues/project/0001/live/{part}")
        assert r.status_code == 200 and "x-live-done" not in r.headers, part
    assert "In Progress" in client.get("/issues/project/0001/live/header").text
    assert client.get("/issues/project/0001/live/bogus").status_code == 404
    assert client.get("/issues/project/9999/live/runs").status_code == 404

    # run finished but the orchestrator still owns the issue: keep polling
    client.fx.db.finish_run(running, outcome="tests_passed", summary="ok")
    assert "x-live-done" not in client.get("/issues/project/0001/live/runs").headers
    # nothing can change any more: stop
    client.fx.stores["project"].transition("0001", Status.IN_REVIEW, actor=ORCHESTRATOR)
    for part in ("header", "timeline", "runs"):
        assert client.get(f"/issues/project/0001/live/{part}").headers["x-live-done"] == "1"
    # ...unless a run is somehow still running
    add_run(client, "review")
    assert "x-live-done" not in client.get("/issues/project/0001/live/runs").headers


def test_is_live_statuses():
    class Stub:
        def __init__(self, s):
            self.status = s

    assert issue_view.is_live(Stub(Status.ACCEPTED), []) and issue_view.is_live(Stub(Status.CHANGES_REQUESTED), [])
    assert not issue_view.is_live(Stub(Status.MERGED), []) and not issue_view.is_live(Stub(Status.NEEDS_INFO), [])
    assert issue_view.is_live(Stub(Status.MERGED), [{"status": "running", "outcome": None}])


def test_fragments_require_login(client):
    anon = TestClient(client.app, follow_redirects=False)
    r = anon.get("/issues/project/0001/live/timeline")
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_page_polls_fragments(client):
    seed(client)
    html = client.get("/issues/project/0001").text
    for part in ("header", "timeline", "runs"):
        assert f'data-live-src="/issues/project/0001/live/{part}"' in html
    assert "/static/live.js" in html


def test_action_cards_keep_form_contract(client):
    store = client.fx.stores["project"]
    i = store.create(title="t", body="b", actor=human("admin"))
    html = client.get(f"/issues/project/{i.id}").text
    assert 'action="/issues/project/0001/accept"' in html and 'action="/issues/project/0001/reject"' in html
    assert html.count('name="csrf"') >= 3 and 'name="reason"' in html  # topbar logout + two forms
    store.transition(i.id, Status.ACCEPTED, actor=human("admin"))
    store.transition(i.id, Status.IN_PROGRESS, actor=ORCHESTRATOR)
    store.comment(i.id, author=agent("implement", "r_1"), kind="question", body="Which database should I use?")
    store.transition(i.id, Status.NEEDS_INFO, actor=agent("implement", "r_1"))
    html = client.get(f"/issues/project/{i.id}").text
    assert 'action="/issues/project/0001/answer"' in html and 'name="answer"' in html and "Which database" in html
    assert "Answer and re-queue" in html


def test_review_and_blocked_cards(client):
    iid = seed(client)
    store = client.fx.stores["project"]
    store.transition(iid, Status.IN_REVIEW, actor=ORCHESTRATOR)
    html = client.get(f"/issues/project/{iid}").text
    assert "Review the change" in html and f'href="/issues/project/{iid}/review"' in html
    j = store.create(title="u", body="b", actor=human("admin"), status=Status.ACCEPTED).id
    store.transition(j, Status.IN_PROGRESS, actor=ORCHESTRATOR)
    store.transition(j, Status.BLOCKED, actor=ORCHESTRATOR, reason="stuck")
    html = client.get(f"/issues/project/{j}").text
    assert f'action="/issues/project/{j}/retry"' in html and "Re-queue" in html


def test_long_body_is_collapsed_and_msg_redirect_query(client):
    store = client.fx.stores["project"]
    i = store.create(title="t", body="para one. " * 120, actor=human("admin"))
    html = client.get(f"/issues/project/{i.id}").text
    assert "Show full description" in html
    t = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = client.post(f"/issues/project/{i.id}/accept", data={"csrf": t})
    assert r.headers["location"].startswith("/issues/project/0001?msg=")
    assert "Issue is now accepted" in client.get(r.headers["location"]).text
