"""FastAPI app factory. Everything except /login and /healthz requires an admin session."""
from __future__ import annotations

import secrets
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from ..core.config import ServerConfig
from ..core.files import restrict, write_private
from ..core.users import UserStore
from . import present
from .auth import Auth, NotAuthenticated, PasswordChangeRequired
from .claims import Claims
from .mail import make_mailer
from .routes import accounts, views


def _secret(fx) -> str:
    if fx.cfg.server.secret_key:
        return fx.cfg.server.secret_key
    p = fx.cfg.data_dir / "secret_key"
    restrict(p)
    key = p.read_text().strip() if p.exists() else ""
    if not key:  # also an empty file, left by a write that failed: signing with "" would let anyone forge a session
        key = secrets.token_urlsafe(48)
        write_private(p, key)
    return key


def _secure_cookies(s: ServerConfig) -> bool:
    return s.public_url.startswith("https://") if s.secure_cookies == "auto" else bool(s.secure_cookies)


def create_app(fx, scheduler=None) -> FastAPI:
    s = fx.cfg.server
    app = FastAPI(title=s.title, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.fx, app.state.scheduler = fx, scheduler
    app.state.claims = Claims()
    secret = _secret(fx)
    users = UserStore(fx.db, secret)
    app.state.auth = Auth(secret, users, fx.cfg.auth, make_mailer(fx.cfg.email, fx.cfg.data_dir), title=s.title,
                          public_url=s.public_url, secure_cookies=_secure_cookies(s))
    app.state.auth.seed_admin(s)
    app.state.templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
    app.state.templates.env.globals.update(factory_title=s.title, target_label=fx.cfg.target_label)
    present.install(app.state.templates.env)
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

    @app.exception_handler(NotAuthenticated)
    async def _unauth(request: Request, exc: NotAuthenticated):
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(PasswordChangeRequired)
    async def _must_change(request: Request, exc: PasswordChangeRequired):
        return RedirectResponse("/account", status_code=303)

    @app.get("/healthz")
    def healthz():
        return JSONResponse({"ok": True, "release": fx.release})

    app.include_router(accounts.router)
    app.include_router(views.router)
    return app
