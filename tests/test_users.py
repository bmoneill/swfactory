"""Users, permissions, emailed invitations and email 2FA."""
import json
import os
import re
import sqlite3
import stat
import time

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from factory.core.config import from_dict
from factory.core.users import PERMS, ROLES, UserError, UserStore, normalize_email, normalize_username
from factory.core.db import Db
from factory.core.models import Status
from factory.web import mail
from factory.web.auth import RateLimiter, hash_password
from factory.web.mail import MailError, SmtpMailer
from tests.test_web import HTTPS, last_code, login, make_client, outbox, token


@pytest.fixture
def client(tmp_path):
    return make_client(tmp_path)


def other(c):
    """A second browser on the same app."""
    c2 = TestClient(c.app, base_url=HTTPS, follow_redirects=False)
    c2.fx = c.fx
    return c2


def invite(c, name="bob", email="bob@example.com", role="viewer", **extra):
    csrf = token(c.get("/users").text)
    return c.post("/users/new", data={"csrf": csrf, "username": name, "email": email, "role": role, **extra})


def temp_pw(c):
    """The temporary password in the most recent invitation email."""
    for m in reversed(outbox(c)):
        found = re.search(r"Temporary password: (\S+)", m["body"])
        if found:
            return found.group(1)
    raise AssertionError("no invitation email")


def db_dump(c):
    con = sqlite3.connect(c.fx.db.path)
    return "\n".join(str(r) for t in ("users", "login_challenges", "audit", "kv")
                     for r in con.execute(f"SELECT * FROM {t}"))


def ready_user(c, name="bob", role="viewer", pw="a-good-long-password"):
    """An invited user who has already chosen a password. Returns their browser."""
    invite(c, name, f"{name}@example.com", role)
    c2 = other(c)
    login(c2, temp_pw(c), user=name)
    csrf = token(c2.get("/account").text)
    c2.post("/account/password", data={"csrf": csrf, "current": temp_pw(c), "new": pw, "confirm": pw})
    return c2


# ---------------------------------------------------------------- email 2FA
def test_password_alone_does_not_sign_in(client):
    r = client.post("/login", data={"username": "admin", "password": "pw", "csrf": token(client.get("/login").text)})
    assert r.headers["location"] == "/login/verify"
    assert client.get("/").status_code == 303                       # no session yet
    assert len(outbox(client)) == 1 and "sign-in code" in outbox(client)[0]["subject"]
    page = client.get("/login/verify").text
    assert "a****@example.com" in page and "admin@example.com" not in page


def test_correct_code_signs_in_once(client):
    assert login(client).headers["location"] == "/"
    assert client.get("/").status_code == 200
    code = last_code(client)
    again = other(client)
    r = again.post("/login", data={"username": "admin", "password": "pw", "csrf": token(again.get("/login").text)})
    assert r.headers["location"] == "/login/verify"
    new_code = last_code(again)
    # the first code belonged to a challenge that is spent
    r = client.post("/login/verify", data={"csrf": "x", "code": code})
    assert r.status_code in (303, 403)
    assert again.get("/").status_code == 303
    r = again.post("/login/verify", data={"csrf": token(again.get("/login/verify").text), "code": new_code})
    assert r.headers["location"] == "/" and again.get("/").status_code == 200


def test_wrong_password_sends_no_code_and_unknown_user_looks_the_same(client):
    for user in ("admin", "nobody"):
        r = client.post("/login", data={"username": user, "password": "bad", "csrf": token(client.get("/login").text)})
        assert r.headers["location"] == "/login?error=Invalid+credentials"
    assert outbox(client) == []


def test_wrong_codes_lock_the_challenge(client):
    client.post("/login", data={"username": "admin", "password": "pw", "csrf": token(client.get("/login").text)})
    good, csrf = last_code(client), token(client.get("/login/verify").text)
    wrong = "000000" if good != "000000" else "111111"
    for _ in range(4):
        assert client.post("/login/verify", data={"csrf": csrf, "code": wrong}).status_code == 400
    r = client.post("/login/verify", data={"csrf": csrf, "code": wrong})
    assert r.status_code == 303 and r.headers["location"].startswith("/login?error=")
    r = client.post("/login/verify", data={"csrf": csrf, "code": good})   # too late, even with the right code
    assert r.status_code == 303 and client.get("/").status_code == 303


def test_expired_code_is_refused(client):
    client.post("/login", data={"username": "admin", "password": "pw", "csrf": token(client.get("/login").text)})
    with client.fx.db._c() as c:
        c.execute("UPDATE login_challenges SET expires=?", (time.time() - 1,))
    r = client.post("/login/verify", data={"csrf": token(client.get("/login/verify").text), "code": last_code(client)})
    assert r.status_code == 303 and client.get("/").status_code == 303


def test_verify_needs_its_csrf_token(client):
    client.post("/login", data={"username": "admin", "password": "pw", "csrf": token(client.get("/login").text)})
    assert client.post("/login/verify", data={"csrf": "nope", "code": last_code(client)}).status_code == 403


def test_resend_has_a_cooldown_and_the_new_code_works(client):
    client.post("/login", data={"username": "admin", "password": "pw", "csrf": token(client.get("/login").text)})
    csrf = token(client.get("/login/verify").text)
    assert client.post("/login/resend", data={"csrf": csrf}).status_code == 429
    assert len(outbox(client)) == 1
    with client.fx.db._c() as c:
        c.execute("UPDATE login_challenges SET last_sent=last_sent-120")
    assert client.post("/login/resend", data={"csrf": csrf}).status_code == 303
    assert len(outbox(client)) == 2
    r = client.post("/login/verify", data={"csrf": csrf, "code": last_code(client)})
    assert r.headers["location"] == "/"


def test_mail_failure_gives_a_generic_error_and_no_pending_login(client, monkeypatch):
    def boom(*a):
        raise MailError("SMTP delivery failed: OSError")
    monkeypatch.setattr(client.app.state.auth.mailer, "send", boom)
    r = client.post("/login", data={"username": "admin", "password": "pw", "csrf": token(client.get("/login").text)})
    assert r.status_code == 503 and "could not be sent" in r.text and "SMTP" not in r.text
    assert "factory_login_2fa" not in r.headers.get("set-cookie", "")


def test_codes_are_rate_limited_per_user(client):
    for _ in range(5):
        r = client.post("/login", data={"username": "admin", "password": "pw",
                                        "csrf": token(client.get("/login").text)})
        assert r.status_code == 303
    r = client.post("/login", data={"username": "admin", "password": "pw", "csrf": token(client.get("/login").text)})
    assert r.status_code == 429 and len(outbox(client)) == 5
    client.app.state.auth.mail_limiter = RateLimiter()
    r = client.post("/login", data={"username": "admin", "password": "pw", "csrf": token(r.text)})
    assert r.headers["location"] == "/login/verify"     # the refusal page carries a working form


def test_a_refused_resend_leaves_the_sent_code_working(client):
    client.post("/login", data={"username": "admin", "password": "pw", "csrf": token(client.get("/login").text)})
    good, csrf = last_code(client), token(client.get("/login/verify").text)
    wrong = "000000" if good != "000000" else "111111"
    assert client.post("/login/verify", data={"csrf": csrf, "code": wrong}).status_code == 400
    auth = client.app.state.auth
    uid = auth.users.by_name("admin").id
    for _ in range(4):                                   # the user has now had the most codes allowed per hour
        auth.mail_limiter.fail(f"u{uid}")
    with client.fx.db._c() as c:
        c.execute("UPDATE login_challenges SET last_sent=last_sent-120")
    r = client.post("/login/resend", data={"csrf": csrf})
    assert r.status_code == 429 and "Too many codes" in r.text
    assert len(outbox(client)) == 1
    with client.fx.db._c() as c:                         # neither the code nor the attempt count was touched
        assert c.execute("SELECT attempts FROM login_challenges WHERE consumed=0").fetchone()[0] == 1
    assert client.post("/login/verify", data={"csrf": csrf, "code": good}).headers["location"] == "/"


def test_a_resent_code_gets_its_full_lifetime(client, monkeypatch):
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    client.post("/login", data={"username": "admin", "password": "pw", "csrf": token(client.get("/login").text)})
    csrf = token(client.get("/login/verify").text)
    clock[0] += 9 * 60                                   # a minute before the first code expires
    assert client.post("/login/resend", data={"csrf": csrf}).status_code == 303
    clock[0] += 3 * 60                                   # past the first sign-in's 10 minutes, within the new code's
    r = client.post("/login/verify", data={"csrf": csrf, "code": last_code(client)})
    assert r.headers["location"] == "/"


def test_failed_passwords_from_elsewhere_do_not_lock_out_the_real_user(client):
    for i in range(6):                                   # someone guessing from many addresses
        attacker = TestClient(client.app, base_url=HTTPS, follow_redirects=False, client=(f"10.0.0.{i}", 1))
        attacker.post("/login", data={"username": "admin", "password": "guess",
                                      "csrf": token(attacker.get("/login").text)})
    attacker = TestClient(client.app, base_url=HTTPS, follow_redirects=False, client=("10.0.1.1", 1))
    r = attacker.post("/login", data={"username": "admin", "password": "guess",
                                      "csrf": token(attacker.get("/login").text)})
    assert r.status_code == 429                          # wrong passwords for the account are still refused
    r = attacker.post("/login", data={"username": "admin", "password": "pw", "csrf": token(r.text)})
    assert r.headers["location"] == "/login/verify"     # that page's form still takes the right password
    assert login(client).headers["location"] == "/"     # the right password still reaches the emailed code
    assert client.get("/").status_code == 200


def test_without_2fa_the_per_user_limit_still_holds(client):
    client.app.state.auth.cfg.two_factor = "off"
    for i in range(5):
        attacker = TestClient(client.app, base_url=HTTPS, follow_redirects=False, client=(f"10.0.0.{i}", 1))
        attacker.post("/login", data={"username": "admin", "password": "guess",
                                      "csrf": token(attacker.get("/login").text)})
    assert login(client).status_code == 429             # no second factor to fall back on


def test_two_factor_defaults_to_whether_a_mailer_is_configured():
    targets = {"targets": {"p": {"code_repo": "c", "issues_repo": "i"}}}
    assert from_dict(targets).auth.two_factor == "off"
    assert from_dict({"email": {"kind": "outbox"}, **targets}).auth.two_factor == "email"
    assert from_dict({"auth": {"two_factor": "off"}, "email": {"kind": "outbox"}, **targets}).auth.two_factor == "off"
    assert from_dict({"auth": {"two_factor": "email"}, **targets}).auth.two_factor == "email"


@pytest.mark.parametrize("server,needle", [({"admin_user": "ben@example.com"}, "server.admin_user"),
                                           ({"admin_email": "not-an-address"}, "not a valid email"),
                                           ({}, "server.admin_email (or FACTORY_ADMIN_EMAIL) is not set")])
def test_serve_refuses_to_seed_an_admin_who_could_not_sign_in(tmp_path, capsys, monkeypatch, server, needle):
    from factory import cli
    lines = "\n".join(f'{k} = "{v}"' for k, v in server.items())
    (tmp_path / "factory.toml").write_text(f"""
[server]
data_dir = "d"
{lines}
[email]
kind = "outbox"
[sandbox]
kind = "local"
[targets.project]
code_repo = "{tmp_path}/c.git"
issues_repo = "{tmp_path}/i.git"
""")
    monkeypatch.setenv("FACTORY_ADMIN_PASSWORD_HASH", hash_password("pw"))
    monkeypatch.delenv("FACTORY_ADMIN_EMAIL", raising=False)
    assert cli.main(["--config", str(tmp_path / "factory.toml"), "serve"]) == 2
    assert needle in capsys.readouterr().err


def test_seeding_a_bad_admin_fails_clearly(tmp_path):
    from tests.test_web import _named_client
    with pytest.raises(ValueError, match="server.admin_user"):
        _named_client(tmp_path, {"admin_user": "Ben O'Neill"})


def test_account_without_email_cannot_get_a_code(tmp_path):
    from tests.test_web import _named_client
    c = _named_client(tmp_path, {})
    c.app.state.auth.cfg.two_factor = "email"
    c.app.state.auth.mailer = mail.OutboxMailer(tmp_path / "ob")
    r = c.post("/login", data={"username": "admin", "password": "pw", "csrf": token(c.get("/login").text)})
    assert r.status_code == 400 and "no email address" in r.text


def test_codes_and_passwords_are_never_stored_in_plaintext(client):
    login(client)
    code = last_code(client)
    invite(client)
    pw = temp_pw(client)
    dump = db_dump(client)
    assert code not in dump and pw not in dump
    assert "invite_sent" in dump and "code_sent" in dump


# ---------------------------------------------------------------- invitations
def test_invite_emails_a_temporary_password_and_a_sign_in_link(client):
    login(client)
    r = invite(client)
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    m = [m for m in outbox(client) if "Temporary" in m["body"]][-1]
    assert m["to"] == "bob@example.com" and "https://factory.example.com/login" in m["body"]
    pw = temp_pw(client)
    assert len(pw) >= 20 and pw not in client.get("/users").text      # the admin never sees it
    assert re.fullmatch(r"[A-Za-z0-9]+", pw)
    assert pw not in m["subject"] and pw not in m["body"].split("Sign in here:")[1]  # not in the link


def test_temporary_passwords_are_unique(client):
    login(client)
    invite(client, "bob", "bob@example.com")
    invite(client, "carol", "carol@example.com")
    pws = [json_pw for json_pw in (re.search(r"Temporary password: (\S+)", m["body"]).group(1)
                                   for m in outbox(client) if "Temporary" in m["body"])]
    assert len(set(pws)) == 2


def test_first_login_forces_a_password_change(client):
    login(client)
    invite(client)
    bob = other(client)
    r = login(bob, temp_pw(client), user="bob")
    assert r.headers["location"] == "/account"
    for path in ("/", "/issues", "/runs", "/controls"):
        assert bob.get(path).headers["location"] == "/account"
    assert "Choose your own password" in bob.get("/account").text
    csrf = token(bob.get("/account").text)
    tmp = temp_pw(client)
    bad = [("wrong", "a-good-long-password", "a-good-long-password"), (tmp, "short", "short"),
           (tmp, "a-good-long-password", "different-long-password"), (tmp, tmp, tmp)]
    for cur, new, conf in bad:
        r = bob.post("/account/password", data={"csrf": csrf, "current": cur, "new": new, "confirm": conf})
        assert "err=" in r.headers["location"]
    assert bob.get("/").status_code == 303
    r = bob.post("/account/password", data={"csrf": csrf, "current": tmp, "new": "a-good-long-password",
                                            "confirm": "a-good-long-password"})
    assert "msg=" in r.headers["location"]
    assert bob.get("/").status_code == 200
    # the temporary password is dead, the new one works
    assert login(other(client), tmp, user="bob").headers["location"].startswith("/login?error")
    assert login(other(client), "a-good-long-password", user="bob").headers["location"] == "/"


def test_temporary_password_expires(client):
    login(client)
    invite(client)
    with client.fx.db._c() as c:
        c.execute("UPDATE users SET temp_expires=? WHERE username='bob'", (time.time() - 1,))
    n = len(outbox(client))
    r = login(other(client), temp_pw(client), user="bob")
    assert r.headers["location"].startswith("/login?error") and len(outbox(client)) == n
    # an admin can resend, which issues a fresh one
    csrf = token(client.get("/users/bob").text)
    assert "msg=" in client.post("/users/bob/resend", data={"csrf": csrf}).headers["location"]
    assert login(other(client), temp_pw(client), user="bob").headers["location"] == "/account"


def test_failed_delivery_is_marked_and_can_be_resent(client, monkeypatch):
    login(client)
    real = client.app.state.auth.mailer.send
    monkeypatch.setattr(client.app.state.auth.mailer, "send", lambda *a: (_ for _ in ()).throw(MailError("down")))
    r = invite(client)
    assert "err=" in r.headers["location"] and "invite not delivered" in client.get("/users").text
    monkeypatch.setattr(client.app.state.auth.mailer, "send", real)
    csrf = token(client.get("/users/bob").text)
    assert "msg=" in client.post("/users/bob/resend", data={"csrf": csrf}).headers["location"]
    assert client.app.state.auth.users.by_name("bob").invite_state == "sent"


@pytest.mark.parametrize("name,email", [("Bob Smith", "b@example.com"), ("bob", "not-an-email"),
                                        ("bob", "b@example.com\nBcc: evil@example.com"), ("a:b", "b@example.com"),
                                        ("bob", "b@example.com,evil@example.com")])
def test_invalid_users_are_rejected(client, name, email):
    login(client)
    assert "err=" in invite(client, name, email).headers["location"]
    assert client.app.state.auth.users.list()[0].username == "admin" and len(client.app.state.auth.users.list()) == 1
    assert len(outbox(client)) == 1                                  # just the admin's login code


def test_duplicate_username_and_email_are_rejected(client):
    login(client)
    invite(client)
    assert "err=" in invite(client, "bob", "other@example.com").headers["location"]
    assert "err=" in invite(client, "robert", "BOB@example.com").headers["location"]


def test_inviting_needs_a_configured_mailer_and_public_url(client):
    login(client)
    client.app.state.auth.public_url = ""
    assert "err=" in invite(client).headers["location"]
    assert client.app.state.auth.users.by_name("bob") is None


# ---------------------------------------------------------------- permissions
def test_every_route_requires_a_signed_in_user(client):
    public = {"/login", "/login/verify", "/login/resend", "/healthz"}
    seen = 0
    routes = []
    for r in client.app.routes:   # include_router wraps its routes; look through the wrapper
        routes += list(r.original_router.routes) if hasattr(r, "original_router") else [r]
    for r in routes:
        if isinstance(r, APIRoute) and r.path not in public:
            seen += 1
            assert any(getattr(d.call, "is_auth_dependency", False) for d in r.dependant.dependencies), r.path
    assert seen > 20


VIEWER_FORBIDDEN = [("/issues/new", {"target": "project", "title": "x"}), ("/issues/project/0001/accept", {}),
                    ("/issues/project/0001/reject", {"reason": "r"}), ("/issues/project/0001/answer", {"answer": "a"}),
                    ("/issues/project/0001/retry", {}), ("/issues/project/0001/merge", {"sha": "x"}),
                    ("/issues/project/0001/request-changes", {"reason": "r"}),
                    ("/issues/project/0001/reject-review", {"reason": "r"}), ("/feedback/add", {"text": "t"}),
                    ("/feedback/1/dismiss", {}), ("/controls/pause", {"paused": "1"}),
                    ("/controls/budget", {"max_cost_per_day": "1"}), ("/controls/restart", {}), ("/users/new", {}), ("/users/admin/access", {}),
                    ("/users/admin/email", {}), ("/users/admin/disabled", {}), ("/users/admin/resend", {})]


def test_viewer_can_read_but_not_act(client):
    login(client)
    client.fx.stores["project"].create(title="Bug", body="b", actor="human:admin")
    bob = ready_user(client)
    csrf = token(bob.get("/").text)
    for path in ("/", "/issues", "/issues/project/0001", "/runs", "/feedback", "/controls", "/account"):
        assert bob.get(path).status_code == 200, path
    for path in ("/users", "/audit", "/issues/new", "/users/admin"):
        assert bob.get(path).status_code == 403, path
    for path, data in VIEWER_FORBIDDEN:
        assert bob.post(path, data={"csrf": csrf, **data}).status_code == 403, path
    assert client.fx.stores["project"].get("0001").status == Status.PROPOSED
    nav = bob.get("/").text.split("</nav>")[0]
    assert "New issue" not in nav and "Users" not in nav
    assert "Accept" not in bob.get("/issues/project/0001").text


def test_contributor_can_propose_but_not_accept(client):
    login(client)
    bob = ready_user(client, role="contributor")
    csrf = token(bob.get("/issues/new").text)
    assert 'name="accept"' not in bob.get("/issues/new").text
    r = bob.post("/issues/new", data={"csrf": csrf, "target": "project", "title": "T", "body": "b"})
    assert r.headers["location"] == "/issues/project/0001"
    assert client.fx.stores["project"].get("0001").status == Status.PROPOSED
    r = bob.post("/issues/new", data={"csrf": csrf, "target": "project", "title": "T2", "body": "b", "accept": "1"})
    assert r.status_code == 403 and len(client.fx.stores["project"].list()) == 1
    assert bob.post("/issues/project/0001/accept", data={"csrf": csrf}).status_code == 403


def test_reviewer_can_accept_and_actions_are_attributed_to_them(client):
    login(client)
    bob = ready_user(client, role="reviewer")
    client.fx.stores["project"].create(title="Bug", body="b", actor="human:admin")
    csrf = token(bob.get("/").text)
    assert bob.post("/issues/project/0001/accept", data={"csrf": csrf}).status_code == 303
    assert client.fx.stores["project"].get("0001").status == Status.ACCEPTED
    assert client.fx.stores["project"].history("0001")[-1]["trailers"]["Actor"] == "human:bob"
    assert bob.get("/users").status_code == 403


def test_custom_permissions(client):
    login(client)
    invite(client, role="custom", **{"perm_controls.manage": "1"})
    assert client.app.state.auth.users.by_name("bob").perms == frozenset({"controls.manage"})
    assert client.app.state.auth.users.by_name("bob").role == "custom"


def test_permission_changes_apply_immediately(client):
    login(client)
    bob = ready_user(client)
    csrf = token(bob.get("/").text)
    assert bob.post("/controls/pause", data={"csrf": csrf, "paused": "1"}).status_code == 403
    acsrf = token(client.get("/users/bob").text)
    client.post("/users/bob/access", data={"csrf": acsrf, "role": "operator"})
    assert bob.post("/controls/pause", data={"csrf": csrf, "paused": "1"}).status_code == 303
    client.post("/users/bob/access", data={"csrf": acsrf, "role": "viewer"})
    assert bob.post("/controls/pause", data={"csrf": csrf, "paused": "0"}).status_code == 403


def test_stored_permissions_that_no_longer_exist_are_ignored(client):
    login(client)
    users = client.app.state.auth.users
    stored = {"admin": [*PERMS, "rollback"], "op": [*ROLES["operator"], "rollback"],
              "cust": ["deploy.restart", "rollback"]}
    for name in ("op", "cust"):
        users.create(name, f"{name}@example.com", [], password_hash="x", created_by="t")
    with client.fx.db._c() as c:                         # rows as written when "rollback" was a permission
        for name, perms in stored.items():
            c.execute("UPDATE users SET perms=? WHERE username=?", (json.dumps(perms), name))
    assert [(u.username, u.role) for u in users.list()] == [("admin", "admin"), ("cust", "custom"), ("op", "operator")]
    assert users.by_name("cust").perms == {"deploy.restart"} and users.by_name("admin").perms == set(PERMS)
    page = client.get("/users/cust").text
    assert "Restart the factory" in page and "rollback" not in page
    r = client.post("/users/cust/access", data={"csrf": token(page), "role": "custom", "perm_deploy.restart": "1",
                                                "perm_rollback": "1"})   # a form opened before the upgrade
    assert "msg=" in r.headers["location"] and users.by_name("cust").perms == {"deploy.restart"}
    assert client.get("/account").status_code == 200


def test_disabling_a_user_ends_their_session(client):
    login(client)
    bob = ready_user(client)
    assert bob.get("/").status_code == 200
    csrf = token(client.get("/users/bob").text)
    client.post("/users/bob/disabled", data={"csrf": csrf, "disabled": "1"})
    assert bob.get("/").headers["location"] == "/login"
    n = len(outbox(client))
    assert login(other(client), "a-good-long-password", user="bob").headers["location"].startswith("/login?error")
    assert len(outbox(client)) == n                                  # a disabled user gets no code
    client.post("/users/bob/disabled", data={"csrf": csrf, "disabled": "0"})
    assert login(other(client), "a-good-long-password", user="bob").headers["location"] == "/"


def test_changing_a_password_signs_out_other_sessions(client):
    login(client)
    bob = ready_user(client)
    bob2 = other(client)
    login(bob2, "a-good-long-password", user="bob")
    assert bob2.get("/").status_code == 200
    csrf = token(bob.get("/account").text)
    bob.post("/account/password", data={"csrf": csrf, "current": "a-good-long-password",
                                        "new": "another-long-password", "confirm": "another-long-password"})
    assert bob.get("/").status_code == 200                           # the session that changed it stays
    assert bob2.get("/").status_code == 303


def test_admin_reset_signs_the_user_out_and_forces_a_change(client):
    login(client)
    bob = ready_user(client)
    csrf = token(client.get("/users/bob").text)
    client.post("/users/bob/resend", data={"csrf": csrf})
    assert bob.get("/").status_code == 303
    assert login(other(client), "a-good-long-password", user="bob").headers["location"].startswith("/login?error")
    assert login(other(client), temp_pw(client), user="bob").headers["location"] == "/account"


def test_a_failed_reset_email_changes_nothing(client, monkeypatch):
    login(client)
    bob = ready_user(client)
    mailer = client.app.state.auth.mailer
    real = mailer.send
    monkeypatch.setattr(mailer, "send", lambda *a: (_ for _ in ()).throw(MailError("down")))
    csrf = token(client.get("/users/bob").text)
    r = client.post("/users/bob/resend", data={"csrf": csrf})
    assert "nothing%20was%20changed" in r.headers["location"]
    assert bob.get("/").status_code == 200                                    # still signed in
    monkeypatch.setattr(mailer, "send", real)                                 # mail works again for the code
    assert login(other(client), "a-good-long-password", user="bob").headers["location"] == "/"
    assert not client.app.state.auth.users.by_name("bob").must_change


def test_an_invite_that_never_went_out_cannot_be_signed_in_to(client, monkeypatch):
    login(client)
    monkeypatch.setattr(client.app.state.auth.mailer, "send", lambda *a: (_ for _ in ()).throw(MailError("down")))
    invite(client)
    auth = client.app.state.auth
    assert auth.users.by_name("bob").password_hash == ""
    assert auth.check_password("bob", "") is None and auth.check_password("bob", "anything") is None


def test_logout_ends_the_session_on_the_server(client):
    login(client)
    stolen = other(client)
    stolen.cookies.set("factory_session", client.cookies.get("factory_session"))
    second = other(client)
    login(second)                                                             # another device, same user
    assert stolen.get("/").status_code == 200
    client.post("/logout", data={"csrf": token(client.get("/").text)})
    assert stolen.get("/").status_code == 303                                 # a copied cookie stops working
    assert second.get("/").status_code == 200                                 # other sessions are left alone
    assert "logout" in db_dump(client)


def test_changing_the_password_needs_the_current_one_and_is_rate_limited(client):
    login(client)
    csrf = token(client.get("/account").text)
    for _ in range(5):
        r = client.post("/account/password", data={"csrf": csrf, "current": "wrong", "new": "x" * 20, "confirm": "x" * 20})
        assert "not%20right" in r.headers["location"]
    r = client.post("/account/password", data={"csrf": csrf, "current": "pw", "new": "x" * 20, "confirm": "x" * 20})
    assert "Too%20many" in r.headers["location"]


def test_the_last_user_manager_cannot_be_removed(client):
    login(client)
    csrf = token(client.get("/users/admin").text)
    assert "err=" in client.post("/users/admin/disabled", data={"csrf": csrf, "disabled": "1"}).headers["location"]
    assert "err=" in client.post("/users/admin/access", data={"csrf": csrf, "role": "viewer"}).headers["location"]
    assert client.app.state.auth.users.by_name("admin").perms >= {"users.manage"}
    assert not client.app.state.auth.users.by_name("admin").disabled
    invite(client, role="admin")                                     # with a second admin it is allowed
    assert "msg=" in client.post("/users/admin/access", data={"csrf": csrf, "role": "viewer"}).headers["location"]


def test_user_changes_are_audited(client):
    login(client)
    invite(client)
    csrf = token(client.get("/users/bob").text)
    client.post("/users/bob/access", data={"csrf": csrf, "role": "reviewer"})
    client.post("/users/bob/disabled", data={"csrf": csrf, "disabled": "1"})
    page = client.get("/audit").text
    for action in ("login", "user_created", "invite_sent", "perms_changed", "user_disabled", "seed_admin"):
        assert action in page, action


def test_seeded_admin_uses_the_config_hash_once(client):
    u = client.app.state.auth.users.by_name("admin")
    assert u.perms >= {"users.manage", "review.merge"} and u.email == "admin@example.com"
    client.fx.cfg.server.admin_password_hash = hash_password("changed")
    client.app.state.auth.seed_admin(client.fx.cfg.server)           # the database is authoritative now
    assert login(client).headers["location"] == "/"


# ---------------------------------------------------------------- units
def test_validation_helpers():
    assert normalize_username(" Bob.Smith ") == "bob.smith"
    for bad in ("", "a b", "a:b", "-x", "x" * 33, "bob\nalice"):
        with pytest.raises(UserError):
            normalize_username(bad)
    assert normalize_email(" Bob@Example.COM ") == "bob@example.com"
    for bad in ("", "a@b", "a@b.c", "a@@b.com", "a b@c.com", "a@b.com\nBcc: x@y.com", "a@b.com,c@d.com", "a" * 300 + "@b.com"):
        with pytest.raises(UserError):
            normalize_email(bad)


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_secret_files_are_private_from_the_first_byte(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "chmod", lambda *a, **k: pytest.fail("a new file must not need a chmod"))
    old = os.umask(0o022)
    try:
        c = make_client(tmp_path)
        login(c)
        d = c.fx.cfg.data_dir
        with c.fx.db._c() as con:                        # an open connection, so that -wal and -shm exist
            con.execute("INSERT INTO kv VALUES('k', 'v')")
            db_files = sorted(d.glob("factory.db*"))
            assert [p.name for p in db_files] == ["factory.db", "factory.db-shm", "factory.db-wal"]
            assert [_mode(p) for p in db_files] == [0o600] * 3
    finally:
        os.umask(old)
    assert _mode(d) == _mode(d / "outbox") == 0o700 and _mode(d / "secret_key") == 0o600
    assert [_mode(p) for p in (d / "outbox").iterdir()] == [0o600]


def test_existing_installs_are_tightened_on_start(tmp_path):
    c = make_client(tmp_path)
    d = c.fx.cfg.data_dir
    key = (d / "secret_key").read_text()
    for p, mode in ((d, 0o755), (d / "factory.db", 0o644), (d / "secret_key", 0o644)):
        p.chmod(mode)
    c = make_client(tmp_path)
    assert [_mode(p) for p in (d, d / "factory.db", d / "secret_key")] == [0o700, 0o600, 0o600]
    assert (d / "secret_key").read_text() == key and login(c).headers["location"] == "/"


def test_modes_that_cannot_be_changed_are_a_warning(tmp_path, monkeypatch, caplog):
    make_client(tmp_path)
    (tmp_path / "d").chmod(0o755)
    (tmp_path / "d" / "factory.db").chmod(0o644)

    def refuse(*a, **k):
        raise PermissionError(1, "Operation not permitted")
    with monkeypatch.context() as m:
        m.setattr(os, "chmod", refuse)
        assert login(make_client(tmp_path)).headers["location"] == "/"
    assert "factory.db private to this user: Operation not permitted" in caplog.text
    caplog.clear()
    uid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: uid + 1)
    assert login(make_client(tmp_path)).headers["location"] == "/"
    assert "belongs to another user" in caplog.text and _mode(tmp_path / "d") == 0o755


def test_an_empty_secret_key_file_is_replaced(tmp_path):
    make_client(tmp_path)
    key = tmp_path / "d" / "secret_key"
    key.write_text("")
    make_client(tmp_path)
    assert len(key.read_text()) >= 48 and _mode(key) == 0o600


def test_store_code_checks_are_attempt_counted():
    store = UserStore(Db(":memory:"), "secret")
    store.create("bob", "b@example.com", [], password_hash="x", created_by="t")
    cid, code = store.new_challenge(1, 600)
    wrong = "000000" if code != "000000" else "111111"
    assert [store.check_code(cid, wrong)[0] for _ in range(5)] == ["bad"] * 4 + ["locked"]
    assert store.check_code(cid, code) == ("expired", None) or store.check_code(cid, code)[0] == "locked"
    cid2, code2 = store.new_challenge(1, 600)                        # a new challenge voids the old one
    assert store.check_code(cid, code)[0] != "ok"
    assert store.check_code(cid2, code2) == ("ok", 1)
    assert store.check_code(cid2, code2)[0] != "ok"                  # single use


def test_smtp_mailer_uses_tls_and_credentials(monkeypatch):
    calls = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None, context=None):
            calls.append(("connect", host, port, timeout))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self, context=None):
            calls.append(("starttls",))

        def login(self, u, p):
            calls.append(("login", u, p))

        def send_message(self, msg):
            calls.append(("send", msg["From"], msg["To"], msg["Subject"], msg.get_content()))

    monkeypatch.setattr(mail.smtplib, "SMTP", FakeSMTP)
    cfg = from_dict({"email": {"kind": "smtp", "host": "smtp.example.com", "from_addr": "f@example.com",
                               "username": "u"}, "targets": {"p": {"code_repo": "c", "issues_repo": "i"}}}).email
    SmtpMailer(cfg, "s3cret").send("to@example.com", "Hi", "Body")
    assert [c[0] for c in calls] == ["connect", "starttls", "login", "send"]
    assert calls[0][3] == 10.0 and calls[2][2] == "s3cret" and calls[3][1:4] == ("f@example.com", "to@example.com", "Hi")


def test_smtp_failure_never_leaks_details(monkeypatch):
    def boom(*a, **k):
        raise OSError("connection refused to smtp.internal:25 with password hunter2")
    monkeypatch.setattr(mail.smtplib, "SMTP", boom)
    cfg = from_dict({"email": {"kind": "smtp", "host": "h", "from_addr": "f@example.com"},
                     "targets": {"p": {"code_repo": "c", "issues_repo": "i"}}}).email
    with pytest.raises(MailError) as e:
        SmtpMailer(cfg).send("to@example.com", "s", "b")
    assert "hunter2" not in str(e.value) and "internal" not in str(e.value)


def test_smtp_refuses_credentials_without_tls():
    from factory.core.config import EmailConfig
    with pytest.raises(ValueError):
        SmtpMailer(EmailConfig(kind="smtp", host="mail.example.com", from_addr="f@e.com", username="u", starttls=False))
    SmtpMailer(EmailConfig(kind="smtp", host="localhost", from_addr="f@e.com", username="u", starttls=False))


@pytest.mark.parametrize("raw", [{"auth": {"two_factor": "sms"}}, {"auth": {"code_ttl_minutes": 0}},
                                 {"auth": {"min_password_length": 3}}, {"email": {"kind": "pigeon"}},
                                 {"email": {"kind": "smtp"}}, {"server": {"public_url": "ftp://x"}}])
def test_invalid_auth_config_is_rejected(raw):
    with pytest.raises(ValueError):
        from_dict({**raw, "targets": {"p": {"code_repo": "c", "issues_repo": "i"}}})


# ---------------------------------------------------------------- command line
def test_cli_user_commands(tmp_path, capsys, monkeypatch):
    from factory import cli
    (tmp_path / "factory.toml").write_text(f"""
[server]
data_dir = "d"
public_url = "https://f.example.com"
[email]
kind = "outbox"
[sandbox]
kind = "local"
[targets.project]
code_repo = "{tmp_path}/c.git"
issues_repo = "{tmp_path}/i.git"
""")
    run = lambda *a: cli.main(["--config", str(tmp_path / "factory.toml"), "user", *a])
    assert run("create", "root", "--email", "root@example.com", "--role", "admin") == 0
    assert run("create", "bob", "--email", "bob@example.com", "--role", "reviewer") == 0
    assert capsys.readouterr().out.count("invite sent") == 2
    assert run("list") == 0
    assert "bob\treviewer\tbob@example.com\tmust-change-password" in capsys.readouterr().out
    assert run("set-role", "bob", "--role", "viewer") == 0
    with pytest.raises(SystemExit):                       # no silent default: root stays an admin
        run("set-role", "root")
    assert "required: --role" in capsys.readouterr().err
    assert run("list") == 0 and "root\tadmin\t" in capsys.readouterr().out
    assert run("disable", "bob") == 0
    assert run("list") == 0 and "bob\tviewer\tbob@example.com\tdisabled" in capsys.readouterr().out
    assert run("set-email", "bob", "--email", "nope") == 1
    assert run("disable", "root") == 1                    # the last user manager cannot be disabled
    assert run("enable", "ghost") == 1
    assert "no such user" in capsys.readouterr().err
    msgs = [json.loads(f.read_text()) for f in (tmp_path / "d" / "outbox").glob("*.json")]
    assert len(msgs) == 2 and all("Temporary password" in m["body"] for m in msgs)


def test_cli_create_without_a_mailer_creates_nobody(tmp_path, capsys):
    from factory import cli
    (tmp_path / "factory.toml").write_text(f"""
[server]
data_dir = "d"
[email]
kind = "outbox"
[sandbox]
kind = "local"
[targets.project]
code_repo = "{tmp_path}/c.git"
issues_repo = "{tmp_path}/i.git"
""")
    run = lambda *a: cli.main(["--config", str(tmp_path / "factory.toml"), "user", *a])
    assert run("create", "alice", "--email", "alice@example.com") == 2          # no server.public_url
    assert "server.public_url" in capsys.readouterr().err
    assert run("list") == 0 and "alice" not in capsys.readouterr().out


def test_stopping_a_run_needs_controls_manage(client):
    login(client)
    viewer = ready_user(client)
    db = client.fx.db
    rid = db.create_run(target="project", issue_id="0001", role="implement", model="m")
    page = viewer.get(f"/runs/{rid}").text
    assert "Stop run" not in page
    csrf = token(viewer.get("/account").text)
    assert viewer.post(f"/runs/{rid}/stop", data={"csrf": csrf}).status_code == 403
    assert not db.stop_requested(rid)
