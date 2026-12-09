"""Authentication, sessions, CSRF and login rate limiting. PROTECTED PATH."""
from __future__ import annotations

import hmac
import secrets
import threading
import time

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import HTTPException, Request
from itsdangerous import BadSignature, URLSafeTimedSerializer

SESSION_COOKIE = "factory_session"
PRE_CSRF_COOKIE = "factory_login_csrf"
MAX_AGE = 12 * 3600
_ph = PasswordHasher()


class NotAuthenticated(Exception):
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

    def reset(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)


class Auth:
    def __init__(self, secret: str, admin_user: str, password_hash: str, secure_cookies: bool = False):
        self.ser = URLSafeTimedSerializer(secret, salt="factory-session")
        self.user, self.hash, self.secure = admin_user, password_hash, secure_cookies
        self.limiter = RateLimiter()

    def login(self, user: str, password: str) -> bool:
        ok = hmac.compare_digest(user, self.user)
        return verify_password(self.hash, password) and ok

    def new_session(self, user: str) -> str:
        return self.ser.dumps({"user": user, "csrf": secrets.token_urlsafe(24)})

    def read(self, request: Request) -> dict | None:
        tok = request.cookies.get(SESSION_COOKIE)
        if not tok:
            return None
        try:
            return self.ser.loads(tok, max_age=MAX_AGE)
        except BadSignature:
            return None

    def set_cookie(self, response, token: str) -> None:
        response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="strict", secure=self.secure,
                            max_age=MAX_AGE, path="/")


def require_user(request: Request) -> dict:
    s = request.app.state.auth.read(request)
    if not s:
        raise NotAuthenticated()
    return s


def check_csrf(session: dict, token: str | None) -> None:
    if not token or not hmac.compare_digest(token, session["csrf"]):
        raise HTTPException(403, "bad CSRF token")
