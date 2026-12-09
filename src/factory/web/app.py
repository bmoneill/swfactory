"""FastAPI app factory. Everything except /login and /healthz requires an admin session."""
from __future__ import annotations

import secrets
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import present
from .auth import Auth, NotAuthenticated
from .routes import views


def _secret(fx) -> str:
    if fx.cfg.server.secret_key:
        return fx.cfg.server.secret_key
    p = fx.cfg.data_dir / "secret_key"
    if not p.exists():
        p.write_text(secrets.token_urlsafe(48))
        p.chmod(0o600)
    return p.read_text().strip()


def create_app(fx, scheduler=None, secure_cookies: bool = False) -> FastAPI:
    app = FastAPI(title="Software Factory", docs_url=None, redoc_url=None, openapi_url=None)
    s = fx.cfg.server
    app.state.fx, app.state.scheduler = fx, scheduler
    app.state.auth = Auth(_secret(fx), s.admin_user, s.admin_password_hash, secure_cookies)
    app.state.templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
    present.install(app.state.templates.env)
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

    @app.exception_handler(NotAuthenticated)
    async def _unauth(request: Request, exc: NotAuthenticated):
        return RedirectResponse("/login", status_code=303)

    @app.get("/healthz")
    def healthz():
        return JSONResponse({"ok": True, "release": fx.release})

    app.include_router(views.router)
    return app
