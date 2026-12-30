"""Dashboard, issues list, new issue, feedback, controls and login: friendly labels, no raw identifiers."""
import re

import pytest
from fastapi.testclient import TestClient

from factory.core.config import from_dict
from factory.core.models import Status
from factory.runtime import Factory, bootstrap_repos
from factory.web.app import create_app
from factory.web.auth import hash_password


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


def body_text(html):
    """Visible text only: no tags, attributes, style blocks or scripts."""
    html = re.sub(r"<(style|script)\b.*?</\1>", "", html, flags=re.S)
    return re.sub(r"<[^>]+>", " ", html)


def test_login_page_renders(tmp_path):
    cfg = from_dict({"server": {"data_dir": str(tmp_path / "d"), "admin_password_hash": hash_password("pw")},
                     "sandbox": {"kind": "local"},
                     "targets": {"project": {"code_repo": str(tmp_path / "c.git"), "issues_repo": str(tmp_path / "i.git")}}},
                    base_dir=tmp_path)
    bootstrap_repos(cfg)
    html = TestClient(create_app(Factory(cfg))).get("/login").text
    assert 'name="username"' in html and 'name="password"' in html and 'name="csrf"' in html
    assert "Sign in" in html and "topbar" not in html  # nav hidden while logged out


def test_dashboard_tiles_labels_and_actions(client):
    store = client.fx.stores["project"]
    store.create(title="Needs review", body="b", actor="human:admin", labels=[], status=Status.ACCEPTED)
    p = store.create(title="Proposed thing", body="b", actor="human:admin", labels=[], status=Status.PROPOSED)
    r = store.create(title="Working on it", body="b", actor="human:admin", labels=[], status=Status.ACCEPTED)
    store.transition(r.id, Status.IN_PROGRESS, actor="orchestrator")
    client.fx.db.create_run(target="project", issue_id=r.id, role="implement", model="fake:x")
    html = client.get("/").text
    text = body_text(html)
    for label in ("Needs your attention", "In progress", "In review", "Cost today", "Recent issues", "Accept or reject"):
        assert label in text
    assert "Proposed" in text and "In Progress" in text and "Human" in text
    assert "in_progress" not in text and "needs_info" not in text
    assert f"/issues/project/{p.id}" in html
    assert "Implementer" in text  # active run strip
    assert "$0.00" in text


def test_dashboard_paused_banner(client):
    client.fx.budget.set_paused(True)
    html = client.get("/").text
    assert "paused" in html.lower() and 'href="/controls"' in html


def test_dashboard_empty_state(client):
    text = body_text(client.get("/").text)
    assert "Nothing needs your attention" in text or "All clear" in text
    assert "No issues yet" in text


def test_issues_filter_labels_and_sort_links(client):
    store = client.fx.stores["project"]
    store.create(title="Alpha", body="b", actor="human:admin", labels=[], status=Status.PROPOSED)
    store.create(title="Beta", body="b", actor="agent:retro:r_1", labels=[], status=Status.PROPOSED)
    html = client.get("/issues").text
    assert re.search(r'<option value="in_progress"\s*>In Progress</option>', html)
    assert 'value="in_review"' in html and ">In Review<" in html and ">Needs Info<" in html
    assert "sort=title" in html and "sort=status" in html
    assert "Agent: Retro" in html and ">Human<" in html
    sel = client.get("/issues?status=proposed").text
    assert re.search(r'<option value="proposed"\s+selected>Proposed</option>', sel)
    assert "Alpha" in sel
    # direction toggles on the active column
    assert "sort=title&amp;dir=desc" in client.get("/issues?sort=title&dir=asc").text
    assert "No issues match" in client.get("/issues?q=zzzz-nothing").text


def test_new_issue_form_fields(client):
    html = client.get("/issues/new").text
    for name in ("target", "title", "body", "labels", "accept", "csrf"):
        assert f'name="{name}"' in html
    assert "Create and accept (this is my validity decision)" in html


def test_feedback_labels_and_filter_values(client):
    db = client.fx.db
    db.add_feedback(run_id="r_1", role="implement", target="project", issue_id="1", category="tool_problem",
                    text="run_tests output was truncated")
    db.add_feedback(run_id="r_2", role="review", target="project", issue_id="1", category="slow_or_costly",
                    text="Line one.\nLine two with more detail.")
    html = client.get("/feedback").text
    text = body_text(html)
    assert "Tool Problem" in text and "Slow Or Costly" in text and "Implementer" in text and "Reviewer" in text
    assert "tool_problem" not in text and "slow_or_costly" not in text and "implement " not in text
    assert 'option value="tool_problem"' in html  # filters submit raw values
    assert 'details class="raw"' in html  # multi-line text is folded away
    assert 'action="/feedback/1/dismiss"' in html or 'action="/feedback/2/dismiss"' in html
    assert "Raw input to Retro" in text
    assert "tool_problem" not in body_text(client.get("/feedback?category=tool_problem").text)


def test_feedback_issue_ref_link(client):
    db = client.fx.db
    fid = db.add_feedback(run_id="r_1", role="retro", target="project", issue_id="", category="process", text="x")
    db.set_feedback_status([fid], "clustered", issue_ref="project/0007")
    html = client.get("/feedback").text
    assert 'href="/issues/project/0007"' in html and "Clustered" in body_text(html)


def test_controls_labels_and_field_names(client):
    html = client.get("/controls").text
    text = body_text(html)
    assert "Max Cost Per Day" in text and "Running" in text and "Cost today" in text
    assert "max_cost_per_day" not in text
    assert 'name="max_cost_per_day"' in html and 'name="paused"' in html and 'action="/controls/budget"' in html
    client.fx.budget.set_paused(True)
    html = client.get("/controls").text
    assert "Paused" in body_text(html) and "Resume" in html
    assert "stop before their next model call" in html and "will finish" not in html
