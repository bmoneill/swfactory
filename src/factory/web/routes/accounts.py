"""Sign-in (password + emailed code), the user's own account, and user administration."""
from __future__ import annotations

import secrets
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse

from ...core.users import PERM_LABELS, PERMS, ROLES, UserError
from ..auth import (CHALLENGE_COOKIE, PRE_CSRF_COOKIE, SESSION_COOKIE, TooManyCodes, require_perm,
                    require_user_pending, verify_password)
from ..mail import MailError
from .views import form, render

router = APIRouter()


def _to(path: str, msg: str = "", err: str = "") -> RedirectResponse:
    q = f"?msg={quote(msg)}" if msg else f"?err={quote(err)}" if err else ""
    return RedirectResponse(path + q, status_code=303)


def _ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def _login_page(request: Request, status_code: int = 200, error: str = ""):
    tok = secrets.token_urlsafe(24)
    resp = render(request, "login.html", None, status_code, pre_csrf=tok, error=error)
    request.app.state.auth.set_login_csrf_cookie(resp, tok)
    return resp


def _signed_in(request: Request, user, keys: list[str]):
    """The sign-in is complete: issue a fresh session (never reusing a pre-login token)."""
    auth = request.app.state.auth
    for k in keys:
        auth.limiter.reset(k)
    resp = RedirectResponse("/account" if user.must_change else "/", status_code=303)
    auth.set_cookie(resp, auth.new_session(user))
    auth.delete_cookie(resp, PRE_CSRF_COOKIE)
    auth.delete_cookie(resp, CHALLENGE_COOKIE)
    auth.users.audit(f"human:{user.username}", "login", user.username)
    return resp


# ---------------------------------------------------------------- sign in
@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return _login_page(request, error=request.query_params.get("error", ""))


@router.post("/login")
async def login(request: Request):
    auth = request.app.state.auth
    f = await request.form()
    username = str(f.get("username", ""))[:64].strip().lower()
    keys = [f"ip:{_ip(request)}", f"user:{username}"]
    too_many = lambda: _login_page(request, 429, "Too many attempts; try later.")
    if auth.limiter.blocked(keys[0]):
        return too_many()
    pre = request.cookies.get(PRE_CSRF_COOKIE, "")
    if not pre and auth.secure:  # expired, or a Secure cookie that the browser dropped on a plain http page
        raise HTTPException(403, "bad CSRF token: the browser sent no sign-in cookie. Reload the sign-in page. If you "
                                 "are not using https, do so, or set [server] secure_cookies = false")
    if not pre or not secrets.compare_digest(pre, str(f.get("csrf", ""))):
        raise HTTPException(403, "bad CSRF token")
    # An attempt counts from here on, before the slow password check, so parallel requests cannot pass the limit
    if not auth.limiter.take(keys[0]):
        return too_many()
    # Failures against one username come from anywhere, so the per-user limit must not shut the real user out.
    # While it is tripped, wrong passwords are refused as before, but a right one still goes on to the emailed
    # code, which an attacker without the mailbox cannot pass. Without 2FA there is no such check: refuse it.
    user_blocked = not auth.limiter.take(keys[1])
    user = await run_in_threadpool(auth.check_password, username, str(f.get("password", "")))
    if not user:
        auth.users.audit("anon", "login_failed", username[:40])
        if user_blocked:
            return too_many()
        return RedirectResponse("/login?error=Invalid+credentials", status_code=303)
    # the password was right: take back what was counted, which is nothing for a user key that was already blocked
    auth.limiter.release(keys[0])
    if not user_blocked:
        auth.limiter.release(keys[1])
    if not auth.two_factor:
        if user_blocked:
            return too_many()
        return _signed_in(request, user, keys)
    try:
        token = await run_in_threadpool(auth.begin_login, user)
    except TooManyCodes:
        return _login_page(request, 429, "Too many codes requested; try later.")
    except UserError as e:
        return _login_page(request, 400, str(e))
    except MailError:
        return _login_page(request, 503, "The verification code could not be sent. Try again later.")
    resp = RedirectResponse("/login/verify", status_code=303)
    auth.set_challenge_cookie(resp, token)
    auth.delete_cookie(resp, PRE_CSRF_COOKIE)
    return resp


def _verify_page(request: Request, ch: dict, status_code: int = 200, **ctx):
    auth = request.app.state.auth
    return render(request, "login_verify.html", None, status_code, verify_csrf=ch["csrf"],
                  email=auth.challenge_email(ch["cid"]), minutes=auth.cfg.code_ttl_minutes, **ctx)


@router.get("/login/verify", response_class=HTMLResponse)
def verify_page(request: Request):
    ch = request.app.state.auth.read_challenge(request)
    if not ch:
        return RedirectResponse("/login", status_code=303)
    return _verify_page(request, ch, msg=request.query_params.get("msg", ""), error=request.query_params.get("err", ""))


@router.post("/login/verify")
async def verify(request: Request):
    auth = request.app.state.auth
    ch = auth.read_challenge(request)
    if not ch:
        return RedirectResponse("/login?error=Sign-in+expired.+Start+again.", status_code=303)
    f = await request.form()
    if not secrets.compare_digest(str(f.get("csrf", "")), ch["csrf"]):
        raise HTTPException(403, "bad CSRF token")
    ipkey = f"ip:{_ip(request)}"
    if not auth.limiter.take(ipkey):
        return _verify_page(request, ch, 429, error="Too many attempts; try later.")
    status, user = await run_in_threadpool(auth.finish_login, ch["cid"], str(f.get("code", ""))[:16])
    if status == "ok":
        return _signed_in(request, user, [ipkey, f"user:{user.username}"])
    if status == "bad":
        return _verify_page(request, ch, 400, error="That code is not right.")
    resp = RedirectResponse("/login?error=" + quote("That code expired or was tried too often. Sign in again."),
                            status_code=303)
    auth.delete_cookie(resp, CHALLENGE_COOKIE)
    return resp


@router.post("/login/resend")
async def resend(request: Request):
    auth = request.app.state.auth
    ch = auth.read_challenge(request)
    if not ch:
        return RedirectResponse("/login", status_code=303)
    f = await request.form()
    if not secrets.compare_digest(str(f.get("csrf", "")), ch["csrf"]):
        raise HTTPException(403, "bad CSRF token")
    try:
        sent = await run_in_threadpool(auth.resend_code, ch["cid"])
    except TooManyCodes:
        return _verify_page(request, ch, 429, error="Too many codes requested; try later.")
    except MailError:
        return _verify_page(request, ch, 503, error="The code could not be sent. Try again later.")
    if not sent:
        return _verify_page(request, ch, 429, error="Wait a minute before asking for another code.")
    resp = _to("/login/verify", msg="A new code is on its way.")
    auth.set_challenge_cookie(resp, auth.challenge_token(ch["cid"], ch["csrf"]))  # the new code's full lifetime
    return resp


@router.post("/logout")
async def logout(request: Request, session=Depends(require_user_pending)):
    await form(request, session)
    auth = request.app.state.auth
    auth.end_session(session)
    auth.users.audit(f"human:{session['user']}", "logout", session["user"])
    resp = RedirectResponse("/login", status_code=303)
    auth.delete_cookie(resp, SESSION_COOKIE)
    return resp


# ---------------------------------------------------------------- own account
@router.get("/account", response_class=HTMLResponse)
def account(request: Request, session=Depends(require_user_pending)):
    user = request.app.state.auth.users.get(session["uid"])
    return render(request, "account.html", session, user=user, perm_labels=PERM_LABELS,
                  min_len=request.app.state.auth.cfg.min_password_length,
                  msg=request.query_params.get("msg", ""), err=request.query_params.get("err", ""))


@router.post("/account/password")
async def change_password(request: Request, session=Depends(require_user_pending)):
    f = await form(request, session)
    auth = request.app.state.auth
    user = auth.users.get(session["uid"])
    key = f"pw:{user.id}"
    if auth.limiter.blocked(key):
        return _to("/account", err="Too many attempts; try later.")
    current, new = str(f.get("current", "")), str(f.get("new", ""))
    if not verify_password(user.password_hash, current):
        auth.limiter.fail(key)
        return _to("/account", err="The current password is not right.")
    if new != str(f.get("confirm", "")):
        return _to("/account", err="The new passwords do not match.")
    try:
        auth.validate_new_password(new, current)
    except UserError as e:
        return _to("/account", err=str(e))
    await run_in_threadpool(auth.change_password, user, new)
    auth.limiter.reset(key)
    auth.users.audit(f"human:{user.username}", "password_changed", user.username)
    resp = _to("/account", msg="Password changed. Other sessions were signed out.")
    auth.set_cookie(resp, auth.new_session(auth.users.get(user.id)))  # the old token's epoch is now stale
    return resp


# ---------------------------------------------------------------- user administration

def _perms_from_form(f: dict) -> list[str]:
    role = f.get("role", "custom")
    if role in ROLES:
        return list(ROLES[role])
    return [p for p in PERMS if f.get(f"perm_{p}")]


def _target(request: Request, name: str):
    u = request.app.state.auth.users.by_name(name)
    if not u:
        raise HTTPException(404, "no such user")
    return u


@router.get("/users", response_class=HTMLResponse)
def users_page(request: Request, session=Depends(require_perm("users.manage"))):
    auth = request.app.state.auth
    return render(request, "users.html", session, users=auth.users.list(), roles=list(ROLES), perms=PERMS,
                  perm_labels=PERM_LABELS, mail_ready=auth.mailer.configured and bool(auth.public_url),
                  msg=request.query_params.get("msg", ""), err=request.query_params.get("err", ""))


@router.post("/users/new")
async def user_new(request: Request, session=Depends(require_perm("users.manage"))):
    f = await form(request, session)
    auth, actor = request.app.state.auth, f"human:{session['user']}"
    if not auth.mailer.configured or not auth.public_url:
        return _to("/users", err="Set [email] and server.public_url first: new users are invited by email.")
    try:
        user = auth.users.create(f.get("username", ""), f.get("email", ""), _perms_from_form(f), password_hash="",
                                 created_by=actor, must_change=True)
    except UserError as e:
        return _to("/users", err=str(e))
    auth.users.audit(actor, "user_created", user.username, f"role={user.role}")
    sent = await run_in_threadpool(auth.invite, user, actor)
    if not sent:
        return _to("/users", err=f"{user.username} was created but the invitation email failed. Use Resend invite.")
    return _to("/users", msg=f"{user.username} was created and emailed a temporary password.")


@router.get("/users/{name}", response_class=HTMLResponse)
def user_detail(request: Request, name: str, session=Depends(require_perm("users.manage"))):
    return render(request, "user.html", session, u=_target(request, name), roles=list(ROLES), perms=PERMS,
                  perm_labels=PERM_LABELS, mail_ready=request.app.state.auth.mailer.configured,
                  msg=request.query_params.get("msg", ""), err=request.query_params.get("err", ""))


def _admin_action(request, session, name, action, fn, done: str):
    """Run one user-management change, audit it, and return to the user's page."""
    auth, actor = request.app.state.auth, f"human:{session['user']}"
    u = _target(request, name)
    try:
        detail = fn(auth, u)
    except UserError as e:
        return _to(f"/users/{u.username}", err=str(e))
    auth.users.audit(actor, action, u.username, detail or "")
    return _to(f"/users/{u.username}", msg=done)


@router.post("/users/{name}/access")
async def user_access(request: Request, name: str, session=Depends(require_perm("users.manage"))):
    f = await form(request, session)
    perms = _perms_from_form(f)

    def run(auth, u):
        auth.users.set_perms(u.id, perms)
        return "perms=" + ",".join(sorted(perms))
    return _admin_action(request, session, name, "perms_changed", run, "Permissions saved.")


@router.post("/users/{name}/email")
async def user_email(request: Request, name: str, session=Depends(require_perm("users.manage"))):
    f = await form(request, session)

    def run(auth, u):
        auth.users.set_email(u.id, f.get("email", ""))
        return "email changed"
    return _admin_action(request, session, name, "email_changed", run, "Email address saved; the user was signed out.")


@router.post("/users/{name}/disabled")
async def user_disabled(request: Request, name: str, session=Depends(require_perm("users.manage"))):
    f = await form(request, session)
    disable = f.get("disabled") == "1"

    def run(auth, u):
        auth.users.set_disabled(u.id, disable)
    return _admin_action(request, session, name, "user_disabled" if disable else "user_enabled", run,
                         "User disabled and signed out." if disable else "User enabled.")


@router.post("/users/{name}/resend")
async def user_resend(request: Request, name: str, session=Depends(require_perm("users.manage"))):
    await form(request, session)
    auth, actor = request.app.state.auth, f"human:{session['user']}"
    u = _target(request, name)
    if not auth.mailer.configured or not u.email:
        return _to(f"/users/{u.username}", err="Email is not configured, or this user has no email address.")
    try:
        sent = await run_in_threadpool(auth.invite, u, actor, reset=True)
    except UserError as e:
        return _to(f"/users/{u.username}", err=str(e))
    if not sent:
        return _to(f"/users/{u.username}", err="The email could not be sent, so nothing was changed. Try again.")
    return _to(f"/users/{u.username}", msg="A new temporary password was emailed. Their old password and sessions no longer work.")


@router.get("/audit", response_class=HTMLResponse)
def audit_page(request: Request, session=Depends(require_perm("users.manage"))):
    return render(request, "audit.html", session, rows=request.app.state.auth.users.list_audit())
