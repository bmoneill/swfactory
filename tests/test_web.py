import json
import re

import pytest
from fastapi.testclient import TestClient

from factory.core.config import from_dict
from factory.core.models import Status
from factory.runtime import Factory, bootstrap_repos
from factory.web.app import create_app
from factory.web.auth import hash_password

HTTPS = "https://factory.example.com"  # a public https address makes cookies Secure: clients must use https too


def make_client(tmp_path):
    """A signed-out test client on a fresh factory with one project target and an outbox mailer."""
    cfg = from_dict({"server": {"data_dir": str(tmp_path / "d"), "admin_password_hash": hash_password("pw"),
                                "admin_email": "admin@example.com", "public_url": HTTPS},
                     "email": {"kind": "outbox"}, "sandbox": {"kind": "local"},
                     "targets": {"project": {"code_repo": str(tmp_path / "c.git"), "issues_repo": str(tmp_path / "i.git")}}},
                    base_dir=tmp_path)
    bootstrap_repos(cfg)
    fx = Factory(cfg)
    c = TestClient(create_app(fx), base_url=HTTPS, follow_redirects=False)
    c.fx = fx
    return c


@pytest.fixture
def client(tmp_path):
    return make_client(tmp_path)


def token(html):
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def outbox(c):
    d = c.fx.cfg.data_dir / "outbox"
    return [json.loads(p.read_text()) for p in sorted(d.glob("*.json"))] if d.exists() else []


def last_code(c):
    return re.search(r"code is: (\d{6})", outbox(c)[-1]["body"]).group(1)


def login(c, pw="pw", user="admin"):
    """Sign in: password, then (when 2FA is on) the code from the outbox. Returns the final response."""
    t = token(c.get("/login").text)
    r = c.post("/login", data={"username": user, "password": pw, "csrf": t})
    if r.headers.get("location") != "/login/verify":
        return r
    page = c.get("/login/verify")
    return c.post("/login/verify", data={"csrf": token(page.text), "code": last_code(c)})


def test_requires_login(client):
    for path in ("/", "/runs", "/feedback", "/controls", "/issues/new"):
        r = client.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/login"
    assert client.get("/healthz").status_code == 200


def test_login_flow_and_cookie_flags(client):
    assert login(client, "wrong").headers["location"].startswith("/login")
    r = login(client)
    assert r.headers["location"] == "/"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert client.get("/").status_code == 200


def _cookies(r):
    """Set-Cookie headers of a response, by cookie name."""
    return {v.split("=", 1)[0]: v.lower() for v in r.headers.get_list("set-cookie")}


def test_every_cookie_is_secure_when_the_public_url_is_https(client):
    r = client.get("/login")
    seen = [_cookies(r)]
    r = client.post("/login", data={"username": "admin", "password": "pw", "csrf": token(r.text)})
    seen.append(_cookies(r))
    r = client.post("/login/verify", data={"csrf": token(client.get("/login/verify").text), "code": last_code(client)})
    seen.append(_cookies(r))
    seen.append(_cookies(client.post("/logout", data={"csrf": token(client.get("/account").text)})))
    assert [sorted(s) for s in seen] == [
        ["factory_login_csrf"], ["factory_login_2fa", "factory_login_csrf"],
        ["factory_login_2fa", "factory_login_csrf", "factory_session"], ["factory_session"]]
    for v in (v for s in seen for v in s.values()):      # deletions included
        assert "; secure" in v and "httponly" in v and "samesite=strict" in v, v
    assert client.get("/").status_code == 303


@pytest.mark.parametrize("server,secure", [
    ({}, False), ({"public_url": "http://factory.example.com"}, False), ({"public_url": HTTPS}, True),
    ({"public_url": HTTPS, "secure_cookies": False}, False), ({"secure_cookies": True}, True)])
def test_secure_cookies_follow_the_public_url_unless_set(tmp_path, server, secure):
    c = _named_client(tmp_path, server)
    assert ("; secure" in _cookies(c.get("/login"))["factory_login_csrf"]) is secure
    r = login(c)                                         # over plain http
    if secure:                                           # this client drops the cookie, as Safari does
        assert r.status_code == 403 and "secure_cookies = false" in r.text
    else:
        assert r.headers["location"] == "/" and c.get("/").status_code == 200


def test_invalid_secure_cookies_is_rejected():
    with pytest.raises(ValueError, match="server.secure_cookies"):
        from_dict({"server": {"secure_cookies": "yes"}, "targets": {"p": {"code_repo": "c", "issues_repo": "i"}}})


def test_login_rate_limit(client):
    for _ in range(5):
        login(client, "bad")
    r = login(client)
    assert r.status_code == 429
    client.app.state.auth.limiter.reset("ip:testclient")
    r = client.post("/login", data={"username": "admin", "password": "pw", "csrf": token(r.text)})
    assert r.headers["location"] == "/login/verify"     # the form on the refusal page works once the limit has passed


def test_csrf_required_on_post(client):
    login(client)
    r = client.post("/issues/new", data={"target": "project", "title": "x", "body": "y"})
    assert r.status_code == 403
    assert client.fx.stores["project"].list() == []


def test_accept_flow_and_gate(client):
    login(client)
    csrf = token(client.get("/issues/new").text)
    r = client.post("/issues/new", data={"target": "project", "title": "Bug", "body": "b", "csrf": csrf})
    assert r.headers["location"] == "/issues/project/0001"
    assert client.fx.stores["project"].get("0001").status == Status.PROPOSED
    assert "Bug" in client.get("/").text
    r = client.post("/issues/project/0001/accept", data={"csrf": csrf})
    assert client.fx.stores["project"].get("0001").status == Status.ACCEPTED
    h = client.fx.stores["project"].history("0001")[-1]["trailers"]
    assert h["Actor"] == "human:admin" and h["To"] == "accepted"


def test_reject_requires_reason(client):
    login(client)
    csrf = token(client.get("/issues/new").text)
    client.post("/issues/new", data={"target": "project", "title": "Bug", "body": "b", "csrf": csrf})
    client.post("/issues/project/0001/reject", data={"csrf": csrf, "reason": ""})
    assert client.fx.stores["project"].get("0001").status == Status.PROPOSED
    client.post("/issues/project/0001/reject", data={"csrf": csrf, "reason": "dup"})
    assert client.fx.stores["project"].get("0001").status == Status.REJECTED


def test_create_and_accept_checkbox_and_pause(client):
    login(client)
    csrf = token(client.get("/issues/new").text)
    client.post("/issues/new", data={"target": "project", "title": "T", "body": "b", "accept": "1", "csrf": csrf})
    assert client.fx.stores["project"].get("0001").status == Status.ACCEPTED
    client.post("/controls/pause", data={"csrf": csrf, "paused": "1"})
    assert client.fx.budget.paused
    client.post("/controls/budget", data={"csrf": csrf, "max_cost_per_day": "3"})
    assert client.fx.budget.limit("max_cost_per_day") == 3.0


def test_dashboard_attention_and_recent(client):
    login(client)
    store = client.fx.stores["project"]
    store.create(title="Proposed one", body="b", actor="human:admin", labels=[], status=Status.PROPOSED)
    store.create(title="Accepted one", body="b", actor="human:admin", labels=[], status=Status.ACCEPTED)
    html = client.get("/").text
    attention = html.split("Recent issues")[0]
    assert "Proposed one" in attention and "Accepted one" not in attention
    recent = html.split("Recent issues")[1]
    assert "Proposed one" in recent and "Accepted one" in recent
    assert "Accepted one" in client.get("/issues").text


def test_issue_list_sorting_and_runs_page_links(client):
    login(client)
    csrf = token(client.get("/issues/new").text)
    for title in ("Banana", "apple", "Cherry"):
        client.post("/issues/new", data={"target": "project", "title": title, "body": "b", "csrf": csrf})

    def order(qs):
        html = client.get("/issues" + qs).text
        return [t for t in ("Banana", "apple", "Cherry") if t in html], sorted(
            ("Banana", "apple", "Cherry"), key=html.index)

    assert order("?sort=title&dir=asc")[1] == ["apple", "Banana", "Cherry"]
    assert order("?sort=title&dir=desc")[1] == ["Cherry", "Banana", "apple"]
    assert client.get("/issues?sort=bogus&dir=sideways").status_code == 200
    assert "sort=title" in client.get("/issues").text  # header links

    rid = client.fx.db.create_run(target="project", issue_id="1", role="implement", model="fake:x")
    html = client.get("/runs").text
    assert '/issues/project/1"' in html and "implement" in html
    client.fx.db.finish_run(rid, outcome="ok", summary="Added the widget")
    assert "Added the widget" in client.get("/runs").text


def _named_client(tmp_path, server, targets=None):
    cfg = from_dict({"server": {"data_dir": str(tmp_path / "d"), "admin_password_hash": hash_password("pw"), **server},
                     "auth": {"two_factor": "off"}, "sandbox": {"kind": "local"},
                     "targets": targets or {"project": {"code_repo": str(tmp_path / "c.git"),
                                                        "issues_repo": str(tmp_path / "i.git")}}},
                    base_dir=tmp_path)
    bootstrap_repos(cfg)
    fx = Factory(cfg)
    c = TestClient(create_app(fx), follow_redirects=False)
    c.fx = fx
    return c


def test_default_names(client):
    assert "<title>Software Factory</title>" in client.get("/login").text
    login(client)
    client.fx.stores["project"].create(title="Bug", body="b", actor="human:admin")
    page = client.get("/").text
    assert "</span>Software Factory</a>" in page
    assert '<span class="tgt">project #0001</span>' in page


def test_title_and_project_name(tmp_path):
    c = _named_client(tmp_path, {"title": "Acme <Factory>", "project_name": "overachiever"})
    assert "<title>Acme &lt;Factory&gt;</title>" in c.get("/login").text
    login(c)
    c.fx.stores["project"].create(title="Bug", body="b", actor="human:admin")
    page = c.get("/").text
    assert "</span>Acme &lt;Factory&gt;</a>" in page
    assert '<span class="tgt">overachiever #0001</span>' in page and "project #0001" not in page
    nav = page.split("</nav>")[0]
    assert "overachiever" not in nav          # the nav shows only the factory title
    assert ">overachiever</a> / #0001" in c.get("/issues/project/0001").text   # breadcrumb
    new = c.get("/issues/new").text
    assert 'value="project">overachiever<' in new  # the form still posts the target key
    assert c.get("/issues?target=project").status_code == 200


def test_project_name_labels_only_the_project(tmp_path):
    c = _named_client(tmp_path, {"project_name": "overachiever"}, {
        "factory": {"code_repo": str(tmp_path / "f.git"), "issues_repo": str(tmp_path / "fi.git")},
        "app": {"code_repo": str(tmp_path / "c.git"), "issues_repo": str(tmp_path / "i.git")},
        "other": {"code_repo": str(tmp_path / "o.git"), "issues_repo": str(tmp_path / "oi.git")}})
    cfg = c.fx.cfg
    assert [cfg.target_label(t) for t in ("factory", "app", "other")] == ["factory", "overachiever", "other"]


@pytest.mark.parametrize("bad", [{"title": "a\nb"}, {"project_name": "x" * 81}, {"title": 5}])
def test_invalid_names_rejected(tmp_path, bad):
    with pytest.raises(ValueError):
        from_dict({"server": bad, "targets": {"project": {"code_repo": "c", "issues_repo": "i"}}}, base_dir=tmp_path)


def test_blank_title_falls_back(tmp_path):
    cfg = from_dict({"server": {"title": "  "}, "targets": {"project": {"code_repo": "c", "issues_repo": "i"}}},
                    base_dir=tmp_path)
    assert cfg.server.title == "Software Factory" and cfg.target_label("project") == "project"


def test_stop_run(client):
    login(client)
    db = client.fx.db
    rid = db.create_run(target="project", issue_id="0001", role="implement", model="m")
    page = client.get(f"/runs/{rid}")
    assert "Stop run" in page.text
    assert client.post(f"/runs/{rid}/stop", data={"csrf": "bad"}).status_code == 403
    assert not db.stop_requested(rid)
    r = client.post(f"/runs/{rid}/stop", data={"csrf": token(page.text)})
    assert r.status_code == 303 and db.stop_requested(rid)
    assert "stop requested" in client.get(f"/runs/{rid}").text
    db.finish_run(rid, outcome="stopped")
    assert "Stop run" not in client.get(f"/runs/{rid}").text
    assert not db.request_stop(rid)  # finished runs cannot be stopped


def test_stop_run_requires_login(client):
    assert client.post("/runs/r_x/stop", data={"csrf": "x"}).status_code in (303, 401, 403)
