"""Authentication, sessions, permissions, email 2FA, CSRF and login rate limiting. PROTECTED PATH."""
from __future__ import annotations

import hmac
import secrets
import threading
import time

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import HTTPException, Request
from itsdangerous import BadSignature, URLSafeTimedSerializer

from ..core.config import AuthConfig, ServerConfig
from ..core.users import PERMS, User, UserError, UserStore, normalize_email, normalize_username, temp_password
from .mail import MailError, Mailer, invite_message, login_code_message

SESSION_COOKIE = "factory_session"
PRE_CSRF_COOKIE = "factory_login_csrf"
CHALLENGE_COOKIE = "factory_login_2fa"
MAX_AGE = 12 * 3600
_ph = PasswordHasher()
_dummy: str | None = None


class NotAuthenticated(Exception):
    pass


class PasswordChangeRequired(Exception):
    """The signed-in user is still on a temporary password and may only change it."""


class TooManyCodes(Exception):
    pass


def hash_password(pw: str) -> str:
    return _ph.hash(pw)


def verify_password(hashed: str, pw: str) -> bool:
    if not hashed:
        return False
    try:
        return _ph.verify(hashed, pw)
    except (VerificationError, InvalidHashError):
        return False


def _dummy_hash() -> str:
    global _dummy
    if _dummy is None:
        _dummy = _ph.hash(secrets.token_urlsafe(16))
    return _dummy


class RateLimiter:
    def __init__(self, max_failures: int = 5, window: float = 300.0):
        self.max, self.window = max_failures, window
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str) -> list[float]:
        cutoff = time.time() - self.window
        self._fails[key] = [t for t in self._fails.get(key, []) if t > cutoff]
        return self._fails[key]

    def blocked(self, key: str) -> bool:
        with self._lock:
            return len(self._recent(key)) >= self.max

    def fail(self, key: str) -> None:
        with self._lock:
            self._recent(key).append(time.time())

    def take(self, key: str) -> bool:
        """Count an attempt before it is made, or return False if `key` is blocked. In one step: requests that only
        asked `blocked` first would all pass while the earlier ones were still being checked. `release` an attempt
        that turns out not to be a failure."""
        with self._lock:
            recent = self._recent(key)
            if len(recent) >= self.max:
                return False
            recent.append(time.time())
            return True

    def release(self, key: str) -> None:
        with self._lock:
            if self._recent(key):
                self._fails[key].pop()

    def reset(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)


def mask_email(addr: str) -> str:
    local, _, domain = addr.partition("@")
    return f"{local[:1]}{'*' * max(len(local) - 1, 2)}@{domain}"


class Auth:
    def __init__(self, secret: str, users: UserStore, cfg: AuthConfig, mailer: Mailer, *, title: str = "Software Factory",
                 public_url: str = "", secure_cookies: bool = False):
        self.ser = URLSafeTimedSerializer(secret, salt="factory-session")
        self.challenge_ser = URLSafeTimedSerializer(secret, salt="factory-login-2fa")
        self.users, self.cfg, self.mailer = users, cfg, mailer
        self.title, self.public_url, self.secure = title, public_url, secure_cookies
        self.limiter = RateLimiter()                            # failed password / code attempts, by IP and by user
        self.mail_limiter = RateLimiter(max_failures=5, window=3600.0)  # login codes sent, by user

    @property
    def two_factor(self) -> bool:
        return self.cfg.two_factor == "email"

    # ---- passwords
    def check_password(self, username: str, password: str) -> User | None:
        """The user if the credentials are right and the account may sign in. Unknown and disabled users cost the
        same hashing work as real ones, so response time does not reveal which usernames exist."""
        u = self.users.by_name(username)
        usable = u and not u.disabled and u.password_hash  # an invited user whose email never went out has no hash
        ok = verify_password(u.password_hash if usable else _dummy_hash(), password)
        if not (usable and ok) or u.temp_expired:
            return None
        return u

    def validate_new_password(self, password: str, current: str = "") -> None:
        if len(password) < self.cfg.min_password_length:
            raise UserError(f"the new password must be at least {self.cfg.min_password_length} characters")
        if len(password) > 1024:
            raise UserError("the new password is too long")
        if current and hmac.compare_digest(password.encode(), current.encode()):
            raise UserError("the new password must differ from the current one")

    def change_password(self, user: User, password: str) -> int:
        """Set a password the user chose. Ends their temporary-password state and every other session."""
        return self.users.set_password(user.id, hash_password(password))

    def invite(self, user: User, actor: str, *, reset: bool = False) -> bool:
        """Give `user` a fresh temporary password and email it with the sign-in link. The password exists only in
        this function and the message: it is never returned, stored in plaintext, logged or audited.
        Returns whether the email went out. The new password replaces the old one (ending the user's sessions) only
        after it was sent, so a failed send changes nothing but the invite state, and the admin can resend."""
        if not self.public_url:
            raise UserError("server.public_url is not set, so there is no sign-in link to send")
        pw = temp_password(self.cfg.min_password_length)
        hashed = hash_password(pw)
        subject, body = invite_message(self.title, user.username, pw, f"{self.public_url}/login",
                                       self.cfg.temp_password_hours)
        try:
            self.mailer.send(user.email, subject, body)
        except MailError as e:
            self.users.set_invite_state(user.id, "failed")
            self.users.audit(actor, "invite_failed", user.username, str(e))
            return False
        self.users.set_password(user.id, hashed, must_change=True,
                                temp_expires=time.time() + self.cfg.temp_password_hours * 3600)
        self.users.set_invite_state(user.id, "sent")
        self.users.audit(actor, "password_reset_sent" if reset else "invite_sent", user.username)
        return True

    # ---- email codes
    def _take_code_quota(self, user: User) -> None:
        """Count one code for `user`, or raise TooManyCodes if they have been sent too many recently. In one step, so
        parallel requests cannot all pass. Callers do this before touching any challenge, so a refused request never
        replaces a code the user already has or resets its attempts."""
        if not self.mail_limiter.take(f"u{user.id}"):
            raise TooManyCodes()

    def _send_code(self, user: User, code: str) -> None:
        """Email `code`, which the caller has counted with _take_code_quota."""
        subject, body = login_code_message(self.title, code, self.cfg.code_ttl_minutes)
        try:
            self.mailer.send(user.email, subject, body)
        except MailError as e:
            self.users.audit(f"human:{user.username}", "code_send_failed", user.username, str(e))
            raise
        self.users.audit(f"human:{user.username}", "code_sent", user.username)

    def begin_login(self, user: User) -> str:
        """The password was right: email a code and return the signed pending-login cookie value. Raises
        MailError, TooManyCodes or UserError (no address on file)."""
        if not user.email:
            raise UserError("this account has no email address, so a sign-in code cannot be sent; "
                            "ask an administrator")
        self._take_code_quota(user)
        cid, code = self.users.new_challenge(user.id, self.cfg.code_ttl_minutes * 60)
        self._send_code(user, code)
        return self.challenge_token(cid, secrets.token_urlsafe(24))

    def challenge_token(self, cid: str, csrf: str) -> str:
        """The signed pending-login cookie value. Its age is checked against the code lifetime, so it is issued
        again whenever a new code is sent."""
        return self.challenge_ser.dumps({"cid": cid, "csrf": csrf})

    def read_challenge(self, request: Request) -> dict | None:
        tok = request.cookies.get(CHALLENGE_COOKIE)
        if not tok:
            return None
        try:
            p = self.challenge_ser.loads(tok, max_age=self.cfg.code_ttl_minutes * 60)
            return p if isinstance(p, dict) and "cid" in p and "csrf" in p else None
        except BadSignature:
            return None

    def resend_code(self, cid: str) -> bool:
        """Email a new code for an open challenge. False if it is gone or was resent less than a minute ago.
        Raises TooManyCodes, before the challenge is changed, when the user has had too many codes."""
        uid = self.users.challenge_user(cid)
        user = self.users.get(uid) if uid else None
        if not user:
            return False
        self._take_code_quota(user)
        r = self.users.resend_challenge(cid, self.cfg.code_ttl_minutes * 60)
        if not r:
            self.mail_limiter.release(f"u{user.id}")  # no code is sent
            return False
        self._send_code(user, r[1])
        return True

    def finish_login(self, cid: str, code: str) -> tuple[str, User | None]:
        """("ok", user) for a correct code; otherwise ("bad" | "locked" | "expired", None)."""
        status, uid = self.users.check_code(cid, code)
        user = self.users.get(uid) if uid else None
        if status == "ok" and (not user or user.disabled or user.temp_expired):
            return "expired", None
        return status, user

    def challenge_email(self, cid: str) -> str:
        uid = self.users.challenge_user(cid)
        u = self.users.get(uid) if uid else None
        return mask_email(u.email) if u and u.email else ""

    # ---- sessions
    def new_session(self, user: User) -> str:
        self.users.touch_login(user.id)
        return self.ser.dumps({"uid": user.id, "user": user.username, "epoch": user.epoch,
                               "sid": secrets.token_urlsafe(18), "csrf": secrets.token_urlsafe(24)})

    def read(self, request: Request) -> dict | None:
        """The signed-in session, or None. The user's state is read from the database on every request, so a
        disabled account, a changed password or edited permissions take effect immediately."""
        tok = request.cookies.get(SESSION_COOKIE)
        if not tok:
            return None
        try:
            p = self.ser.loads(tok, max_age=MAX_AGE)
            u = self.users.get(p["uid"])
            if not u or u.disabled or u.epoch != p["epoch"] or self.users.session_revoked(p["sid"]):
                return None
            return {"uid": u.id, "user": u.username, "email": u.email, "csrf": p["csrf"], "perms": u.perms,
                    "must_change": u.must_change, "role": u.role, "sid": p["sid"]}
        except (BadSignature, KeyError, TypeError):
            return None

    def end_session(self, session: dict) -> None:
        """Sign this one session out on the server too, so a copy of its cookie stops working. The user's other
        sessions are left alone."""
        self.users.revoke_session(session["sid"], time.time() + MAX_AGE)

    def set_cookie(self, response, token: str) -> None:
        response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="strict", secure=self.secure,
                            max_age=MAX_AGE, path="/")

    def set_challenge_cookie(self, response, token: str) -> None:
        response.set_cookie(CHALLENGE_COOKIE, token, httponly=True, samesite="strict", secure=self.secure,
                            max_age=self.cfg.code_ttl_minutes * 60, path="/login")

    def set_login_csrf_cookie(self, response, token: str) -> None:
        response.set_cookie(PRE_CSRF_COOKIE, token, httponly=True, samesite="strict", secure=self.secure, max_age=900)

    def delete_cookie(self, response, name: str) -> None:
        """Expire a cookie with the attributes it was set with: a browser ignores a deletion with another path, or one
        without Secure for a Secure cookie on a plain http connection."""
        response.delete_cookie(name, path="/login" if name == CHALLENGE_COOKIE else "/", httponly=True,
                               samesite="strict", secure=self.secure)

    # ---- first start
    def seed_admin(self, server: ServerConfig) -> None:
        """On a fresh database, create the configured admin from the config/environment password hash. After
        that the database is authoritative: the environment hash is not consulted again."""
        if not self.seed_pending(server):
            return
        problem = seed_admin_problem(server, self.cfg)
        if problem:
            raise ValueError(problem)
        u = self.users.create(server.admin_user, server.admin_email, PERMS, password_hash=server.admin_password_hash,
                              created_by="config", allow_no_email=True)
        self.users.audit("config", "seed_admin", u.username)

    def seed_pending(self, server: ServerConfig) -> bool:
        return bool(server.admin_password_hash) and not self.users.count()


def seed_admin_problem(server: ServerConfig, cfg: AuthConfig) -> str:
    """Why the configured admin cannot be created as a working account, or "". Checked before seeding so that an
    upgraded install stops with a clear message instead of crashing or creating an admin who cannot sign in."""
    try:
        normalize_username(server.admin_user)
    except UserError as e:
        return (f"server.admin_user = {server.admin_user!r} is not a valid username ({e}). It is now the name the "
                f"first admin signs in with: set it to one, e.g. \"admin\".")
    try:
        normalize_email(server.admin_email, allow_empty=True)
    except UserError:
        return f"server.admin_email (or FACTORY_ADMIN_EMAIL) = {server.admin_email!r} is not a valid email address."
    if cfg.two_factor == "email" and not server.admin_email.strip():
        return ("server.admin_email (or FACTORY_ADMIN_EMAIL) is not set, so the first admin would have nowhere to "
                "receive sign-in codes and could not sign in. Set it, or set [auth] two_factor = \"off\".")
    return ""


def _dependency(perm: str | None, allow_pending: bool):
    def dep(request: Request) -> dict:
        s = request.app.state.auth.read(request)
        if not s:
            raise NotAuthenticated()
        if s["must_change"] and not allow_pending:
            raise PasswordChangeRequired()
        if perm and perm not in s["perms"]:
            raise HTTPException(403, "you do not have permission to do that")
        return s
    dep.is_auth_dependency = True  # tests assert that every route has one
    return dep


def require_perm(perm: str):
    if perm not in PERMS:
        raise ValueError(f"unknown permission {perm!r}")
    return _dependency(perm, False)


require_user = _dependency(None, False)           # any signed-in user
require_user_pending = _dependency(None, True)    # ... including one who must still change a temporary password


def check_csrf(session: dict, token: str | None) -> None:
    if not token or not hmac.compare_digest(token, session["csrf"]):
        raise HTTPException(403, "bad CSRF token")
