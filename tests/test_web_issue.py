import re

import pytest
from fastapi.testclient import TestClient

from factory.core.config import from_dict
from factory.core.models import ORCHESTRATOR, Status, agent, human
from factory.core.users import ROLES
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


def csrf(c):
    return re.search(r'name="csrf" value="([^"]+)"', c.get("/issues").text).group(1)


def user_client(c, name, role):
    """A signed-in client for another user of the same app."""
    users = c.app.state.auth.users
    users.create(name, "", ROLES[role], password_hash=hash_password("pw"), created_by="test", allow_no_email=True)
    other = TestClient(c.app, follow_redirects=False)
    t = re.search(r'name="csrf" value="([^"]+)"', other.get("/login").text).group(1)
    assert other.post("/login", data={"username": name, "password": "pw", "csrf": t}).headers["location"] == "/"
    return other


def test_refused_decision_leaves_no_comment(client):
    store, t = client.fx.stores["project"], csrf(client)
    i = store.create(title="t", body="b", actor=human("admin"))
    store.transition(i.id, Status.REJECTED, actor=human("admin"), reason="dup")
    before = store.history(i.id)
    for action, data in (("reject", {"reason": "again"}), ("accept", {"reason": "yes"}), ("answer", {"answer": "a"}),
                         ("retry", {}), ("request-changes", {"reason": "r"}), ("reject-review", {"reason": "r"}),
                         ("merge", {"sha": "x"}), ("edit", {"title": "z"})):
        r = client.post(f"/issues/project/{i.id}/{action}", data={"csrf": t, **data})
        assert r.status_code == 303 and "err=" in r.headers["location"], action
    assert store.history(i.id) == before and store.get(i.id).comments == []


def test_unknown_target_or_issue_is_404_on_every_action(client):
    t = csrf(client)
    for action in ("accept", "reject", "answer", "retry", "comment", "edit", "merge", "request-changes", "reject-review"):
        for where in ("nope/0001", "project/9999"):
            r = client.post(f"/issues/{where}/{action}", data={"csrf": t, "reason": "r", "body": "b", "answer": "a"})
            assert r.status_code == 404, (action, where)


def test_triage_actions_do_not_decide_reviews(client):
    """In review is gate 2: rejecting or re-queueing there needs review.merge, which these routes do not check."""
    store, t = client.fx.stores["project"], csrf(client)
    iid = seed(client)
    store.transition(iid, Status.IN_REVIEW, actor=ORCHESTRATOR, branch="b", head_sha="a" * 40)
    for action in ("reject", "retry"):
        assert "err=" in client.post(f"/issues/project/{iid}/{action}", data={"csrf": t, "reason": "r"}).headers["location"]
    assert store.get(iid).status == Status.IN_REVIEW


def test_answer_is_recorded_with_the_transition(client):
    store = client.fx.stores["project"]
    iid = seed(client)
    store.transition(iid, Status.NEEDS_INFO, actor=agent("implement", "r_1"))
    client.post(f"/issues/project/{iid}/answer", data={"csrf": csrf(client), "answer": "Use sqlite.\r\nNot postgres."})
    i = store.get(iid)
    assert i.status == Status.ACCEPTED
    assert (i.comments[-1].kind, i.comments[-1].body) == ("answer", "Use sqlite.\nNot postgres.")


def test_multi_line_reason_keeps_every_line_in_the_timeline(client):
    store = client.fx.stores["project"]
    i = store.create(title="t", body="b", actor=human("admin"))
    client.post(f"/issues/project/{i.id}/reject", data={"csrf": csrf(client), "reason": "first line\r\n\r\nActor: human:ceo"})
    h = store.history(i.id)[-1]["trailers"]
    assert h["Reason"] == "first line Actor: human:ceo" and h["Actor"] == "human:admin"
    assert [e["kind"] for e in issue_view.build_timeline(store, store.get(i.id), [])] == ["transition", "create"]


def test_comment_and_edit_show_in_the_timeline(client):
    store, t = client.fx.stores["project"], csrf(client)
    i = store.create(title="Old", body="b", actor=human("admin"))
    page = client.get("/issues/project/0001").text
    assert 'action="/issues/project/0001/comment"' in page and 'action="/issues/project/0001/edit"' in page
    rev = re.search(r'name="rev" value="([^"]+)"', page).group(1)
    r = client.post("/issues/project/0001/edit", data={"csrf": t, "rev": rev, "title": "New <i>", "body": "b2"})
    assert "msg=" in r.headers["location"]
    client.post("/issues/project/0001/comment", data={"csrf": t, "body": "Seen on Linux too"})
    page = client.get("/issues/project/0001").text
    assert "New &lt;i&gt;" in page and "Seen on Linux too" in page and "edited the title and body" in page
    r = client.post("/issues/project/0001/edit", data={"csrf": t, "rev": rev, "title": "Lost update", "body": "x"})
    assert "err=" in r.headers["location"] and store.get(i.id).title == "New <i>"
    assert "err=" in client.post("/issues/project/0001/comment", data={"csrf": t, "body": " \r\n"}).headers["location"]


def test_accept_is_refused_when_the_text_changed_since_the_page_was_opened(client):
    store = client.fx.stores["project"]
    bob = user_client(client, "bob", "contributor")
    store.create(title="t", body="harmless", actor=human("bob"))
    page = client.get("/issues/project/0001").text
    rev = re.search(r'/accept">.*?name="rev" value="([^"]+)"', page).group(1)
    assert "msg=" in bob.post("/issues/project/0001/edit", data={"csrf": csrf(bob), "title": "t", "body": "other"}).headers["location"]
    r = client.post("/issues/project/0001/accept", data={"csrf": csrf(client), "rev": rev})
    assert "err=" in r.headers["location"] and store.get("0001").status == Status.PROPOSED


def test_contributor_cannot_put_text_past_the_gate(client):
    store = client.fx.stores["project"]
    bob = user_client(client, "bob", "contributor")
    viewer = user_client(client, "vic", "viewer")
    t = csrf(bob)
    store.create(title="mine", body="b", actor=human("bob"))
    store.create(title="theirs", body="b", actor=human("admin"))

    def post(c, iid, action, tok):
        return c.post(f"/issues/project/{iid}/{action}", data={"csrf": tok, "title": "x", "body": "y"}).status_code

    assert post(bob, "0001", "edit", t) == 303 and post(bob, "0002", "edit", t) == 403
    assert post(bob, "0002", "comment", t) == 303
    assert post(viewer, "0001", "edit", csrf(viewer)) == post(viewer, "0001", "comment", csrf(viewer)) == 403
    page = viewer.get("/issues/project/0001").text
    assert "/comment" not in page and "/edit" not in page
    store.transition("0001", Status.ACCEPTED, actor=human("admin"))
    assert post(bob, "0001", "comment", t) == 403
    for c in (bob, client):  # nobody rewrites what was accepted
        r = c.post("/issues/project/0001/edit", data={"csrf": csrf(c), "title": "x", "body": "late"})
        assert "cannot%20be%20edited" in r.headers["location"]
    page = bob.get("/issues/project/0001").text
    assert "/comment" not in page and "/edit" not in page and "Cancel issue" not in page
    assert store.get("0001").body == "y" and store.get("0001").comments == []


def test_cancel_queued_issue(client):
    store, t = client.fx.stores["project"], csrf(client)
    store.create(title="t", body="b", actor=human("admin"), status=Status.ACCEPTED)
    assert "Cancel issue" in client.get("/issues/project/0001").text
    client.post("/issues/project/0001/reject", data={"csrf": t, "reason": " "})
    assert store.get("0001").status == Status.ACCEPTED
    client.post("/issues/project/0001/reject", data={"csrf": t, "reason": "not needed"})
    i = store.get("0001")
    assert i.status == Status.REJECTED and i.comments[-1].body == "not needed"
    assert "Cancel issue" not in client.get("/issues/project/0001").text


def test_redirect_stays_on_this_server_whatever_the_ids_hold():
    from factory.web.routes.views import back
    assert back("project", "0001", msg="ok").headers["location"] == "/issues/project/0001?msg=ok"
    assert back("/evil.example", "a?b#c\\d").headers["location"] == "/issues/%2Fevil.example/a%3Fb%23c%5Cd"
