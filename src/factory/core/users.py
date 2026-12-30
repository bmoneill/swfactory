"""User accounts, permissions, email-login challenges and the audit log. PROTECTED PATH.

Passwords are stored only as argon2 hashes and login codes only as HMACs. Nothing in here ever logs or audits a
secret. Permissions are checked by the web layer on every request (web/auth.py); the issue state machine still
decides which actor classes may make which transition.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import dataclass

from .db import Db, now

PERMS = ("issues.create", "issues.triage", "review.merge", "feedback.manage",
         "controls.manage", "deploy.restart", "users.manage")
PERM_LABELS = {
    "issues.create": "Propose issues",
    "issues.triage": "Accept / reject issues, answer questions (gate 1)",
    "review.merge": "Merge, request changes, reject in review (gate 2)",
    "feedback.manage": "Add and dismiss agent feedback",
    "controls.manage": "Pause the factory, change budgets",
    "deploy.restart": "Restart the factory",
    "users.manage": "Manage users and permissions",
}
ROLES: dict[str, tuple[str, ...]] = {
    "viewer": (),
    "contributor": ("issues.create", "feedback.manage"),
    "reviewer": ("issues.create", "issues.triage", "review.merge", "feedback.manage"),
    "operator": ("issues.create", "issues.triage", "review.merge", "feedback.manage",
                 "controls.manage", "deploy.restart"),
    "admin": PERMS,
}

MAX_ATTEMPTS = 5          # wrong codes allowed per challenge
RESEND_COOLDOWN = 60.0    # seconds between codes for one challenge

_USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}\Z")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\Z")
_TEMP_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"  # no look-alikes (0/O, 1/l/I)


class UserError(ValueError):
    """A user-management request that is invalid or not allowed. The message is safe to show."""


def normalize_username(name: str) -> str:
    n = (name or "").strip().lower()
    if not _USERNAME.match(n):
        raise UserError("username must be 1-32 characters: lowercase letters, digits, '.', '_' or '-', "
                        "starting with a letter or digit")
    return n


def normalize_email(addr: str, *, allow_empty: bool = False) -> str:
    a = (addr or "").strip().lower()
    if not a and allow_empty:
        return ""
    if len(a) > 254 or not _EMAIL.match(a):
        raise UserError("not a valid email address")
    return a


def check_perms(perms) -> frozenset[str]:
    p = frozenset(perms)
    unknown = p - set(PERMS)
    if unknown:
        raise UserError(f"unknown permission: {sorted(unknown)[0]}")
    return p


def temp_password(min_length: int = 20) -> str:
    return "".join(secrets.choice(_TEMP_ALPHABET) for _ in range(max(20, min_length)))


@dataclass
class User:
    id: int
    username: str
    email: str
    password_hash: str
    perms: frozenset[str]
    disabled: bool
    must_change: bool
    temp_expires: float | None
    epoch: int
    invite_state: str
    last_login: str | None
    created: str
    created_by: str

    @property
    def role(self) -> str:
        for name, perms in ROLES.items():
            if frozenset(perms) == self.perms:
                return name
        return "custom"

    @property
    def temp_expired(self) -> bool:
        return bool(self.must_change and self.temp_expires and time.time() > self.temp_expires)


def _user(r) -> User:
    # rows may hold permissions that no longer exist ("rollback"): drop them, so that roles still match
    perms = frozenset(json.loads(r["perms"])).intersection(PERMS)
    return User(r["id"], r["username"], r["email"], r["password_hash"], perms,
                bool(r["disabled"]), bool(r["must_change"]), r["temp_expires"], r["epoch"], r["invite_state"],
                r["last_login"], r["created"] or "", r["created_by"] or "")


class UserStore:
    def __init__(self, db: Db, secret: str = ""):
        self.db = db
        self._secret = secret.encode()

    # ---- reads
    def count(self) -> int:
        with self.db._c() as c:
            return c.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def get(self, uid: int) -> User | None:
        with self.db._c() as c:
            r = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        return _user(r) if r else None

    def by_name(self, name: str) -> User | None:
        with self.db._c() as c:
            r = c.execute("SELECT * FROM users WHERE username=?", ((name or "").strip().lower(),)).fetchone()
        return _user(r) if r else None

    def list(self) -> list[User]:
        with self.db._c() as c:
            return [_user(r) for r in c.execute("SELECT * FROM users ORDER BY username").fetchall()]

    # ---- writes
    def create(self, username: str, email: str, perms, *, password_hash: str, created_by: str,
               must_change: bool = False, temp_expires: float | None = None, allow_no_email: bool = False) -> User:
        username, email = normalize_username(username), normalize_email(email, allow_empty=allow_no_email)
        perms = check_perms(perms)
        with self.db._c() as c:
            if c.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                raise UserError("that username is taken")
            if email and c.execute("SELECT 1 FROM users WHERE lower(email)=?", (email,)).fetchone():
                raise UserError("that email address is already used by another user")
            cur = c.execute("INSERT INTO users(username,email,password_hash,perms,must_change,temp_expires,created,"
                            "created_by) VALUES(?,?,?,?,?,?,?,?)",
                            (username, email, password_hash, json.dumps(sorted(perms)), int(must_change),
                             temp_expires, now(), created_by))
            uid = cur.lastrowid
        return self.get(uid)

    def _update(self, uid: int, sql: str, args: tuple) -> None:
        with self.db._c() as c:
            c.execute(sql, (*args, uid))

    def _would_orphan(self, c, uid: int) -> bool:
        """True when `uid` is the only enabled user who can manage users."""
        others = [r for r in c.execute("SELECT perms FROM users WHERE disabled=0 AND id!=?", (uid,)).fetchall()
                  if "users.manage" in json.loads(r["perms"])]
        return not others

    def set_perms(self, uid: int, perms) -> None:
        perms = check_perms(perms)
        with self.db._c() as c:
            if "users.manage" not in perms and self._would_orphan(c, uid):
                raise UserError("at least one enabled user must keep the 'users.manage' permission")
            c.execute("UPDATE users SET perms=? WHERE id=?", (json.dumps(sorted(perms)), uid))

    def set_disabled(self, uid: int, disabled: bool) -> None:
        with self.db._c() as c:
            if disabled and self._would_orphan(c, uid):
                raise UserError("this is the last enabled user who can manage users")
            c.execute("UPDATE users SET disabled=?, epoch=epoch+1 WHERE id=?", (int(disabled), uid))

    def set_email(self, uid: int, email: str) -> None:
        email = normalize_email(email)
        with self.db._c() as c:
            if c.execute("SELECT 1 FROM users WHERE lower(email)=? AND id!=?", (email, uid)).fetchone():
                raise UserError("that email address is already used by another user")
            c.execute("UPDATE users SET email=?, epoch=epoch+1 WHERE id=?", (email, uid))

    def set_password(self, uid: int, password_hash: str, *, must_change: bool = False,
                     temp_expires: float | None = None) -> int:
        """Store a new hash and invalidate every existing session. Returns the new session epoch."""
        with self.db._c() as c:
            c.execute("UPDATE users SET password_hash=?, must_change=?, temp_expires=?, epoch=epoch+1 WHERE id=?",
                      (password_hash, int(must_change), temp_expires, uid))
            return c.execute("SELECT epoch FROM users WHERE id=?", (uid,)).fetchone()[0]

    def set_invite_state(self, uid: int, state: str) -> None:
        self._update(uid, "UPDATE users SET invite_state=? WHERE id=?", (state,))

    def touch_login(self, uid: int) -> None:
        self._update(uid, "UPDATE users SET last_login=? WHERE id=?", (now(),))

    # ---- email login codes
    def _code_hash(self, cid: str, code: str) -> str:
        return hmac.new(self._secret, f"{cid}:{code}".encode(), hashlib.sha256).hexdigest()

    def new_challenge(self, uid: int, ttl_seconds: float) -> tuple[str, str]:
        """Start a login challenge for `uid`, voiding any open one. Returns (challenge id, plaintext code)."""
        cid, code, t = secrets.token_urlsafe(18), f"{secrets.randbelow(10**6):06d}", time.time()
        with self.db._c() as c:
            c.execute("DELETE FROM login_challenges WHERE created < ?", (t - 86400,))
            c.execute("UPDATE login_challenges SET consumed=1 WHERE user_id=? AND consumed=0", (uid,))
            c.execute("INSERT INTO login_challenges(id,user_id,code_hash,expires,last_sent,created) VALUES(?,?,?,?,?,?)",
                      (cid, uid, self._code_hash(cid, code), t + ttl_seconds, t, t))
        return cid, code

    def resend_challenge(self, cid: str, ttl_seconds: float) -> tuple[int, str] | None:
        """A fresh code for an open challenge, at most once per RESEND_COOLDOWN. Returns (user id, code) or None."""
        code, t = f"{secrets.randbelow(10**6):06d}", time.time()
        with self.db._c() as c:
            r = c.execute("SELECT user_id FROM login_challenges WHERE id=? AND consumed=0 AND expires>? "
                          "AND last_sent<=?", (cid, t, t - RESEND_COOLDOWN)).fetchone()
            if not r:
                return None
            c.execute("UPDATE login_challenges SET code_hash=?, expires=?, last_sent=?, attempts=0 WHERE id=?",
                      (self._code_hash(cid, code), t + ttl_seconds, t, cid))
        return r["user_id"], code

    def challenge_user(self, cid: str) -> int | None:
        with self.db._c() as c:
            r = c.execute("SELECT user_id FROM login_challenges WHERE id=? AND consumed=0 AND expires>?",
                          (cid, time.time())).fetchone()
        return r["user_id"] if r else None

    def check_code(self, cid: str, code: str) -> tuple[str, int | None]:
        """Try a code. Returns ("ok", user id) or ("bad" | "locked" | "expired", None). A challenge is spent by
        a correct code and dies after MAX_ATTEMPTS wrong ones; the attempt is counted before the comparison."""
        t = time.time()
        with self.db._c() as c:
            cur = c.execute("UPDATE login_challenges SET attempts=attempts+1 WHERE id=? AND consumed=0 AND expires>? "
                            "AND attempts<?", (cid, t, MAX_ATTEMPTS))
            if cur.rowcount != 1:
                r = c.execute("SELECT consumed, expires, attempts FROM login_challenges WHERE id=?", (cid,)).fetchone()
                return ("locked" if r and r["attempts"] >= MAX_ATTEMPTS else "expired"), None
            r = c.execute("SELECT user_id, code_hash, attempts FROM login_challenges WHERE id=?", (cid,)).fetchone()
            if hmac.compare_digest(r["code_hash"], self._code_hash(cid, "".join(code.split()))):
                c.execute("UPDATE login_challenges SET consumed=1 WHERE id=?", (cid,))
                return "ok", r["user_id"]
            if r["attempts"] >= MAX_ATTEMPTS:
                c.execute("UPDATE login_challenges SET consumed=1 WHERE id=?", (cid,))
                return "locked", None
        return "bad", None

    # ---- signed-out sessions
    def revoke_session(self, sid: str, until: float) -> None:
        """Remember that session `sid` was signed out, until its cookie would have expired anyway."""
        t = time.time()
        with self.db._c() as c:
            c.execute("DELETE FROM revoked_sessions WHERE expires < ?", (t,))
            c.execute("INSERT OR REPLACE INTO revoked_sessions(sid, expires) VALUES(?,?)", (sid, until))

    def session_revoked(self, sid: str) -> bool:
        with self.db._c() as c:
            return c.execute("SELECT 1 FROM revoked_sessions WHERE sid=?", (sid,)).fetchone() is not None

    # ---- audit
    def audit(self, actor: str, action: str, subject: str = "", detail: str = "") -> None:
        with self.db._c() as c:
            c.execute("INSERT INTO audit(ts,actor,action,subject,detail) VALUES(?,?,?,?,?)",
                      (now(), actor[:80], action[:40], subject[:80], detail[:300]))

    def list_audit(self, limit: int = 200) -> list[dict]:
        with self.db._c() as c:
            return [dict(r) for r in c.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]
