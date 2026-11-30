"""Hosted account authority for WireUp — and nothing else.

This is the *only* thing deployed to Render. It answers two questions:

  * "are these credentials valid, and is the account approved?"  (``/api/login``)
  * "is this still-approved session valid?"                      (``/api/me``)

It has no tools, no MCP client, no WireUp backend, no arduino-cli, no model
credentials, and no project data. Every tool runs on the user's machine; this
service only decides who is allowed to run them.

The local agent forwards credentials here once, then mints its own signed
cookie. It re-checks ``/api/me`` every couple of minutes so disabling an
account takes effect, while a hosted outage never locks out an approved user.
"""

from __future__ import annotations

import os
import re
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse

from .admin import (
    SESSION_COOKIE,
    Accounts,
    Identity,
    build_auth,
    issue_session,
    normalize_email,
    validate_password,
)
from .admin_ui import ADMIN_PAGE
from .login_ui import LOGIN_PAGE

VERSION = "1.0.0"
ROLE = "auth-gate"
DEFAULT_DATA_DIR = Path("/app/data")
DEFAULT_ORIGINS = ("https://wireup-agent.onrender.com",)
LOOPBACK_ORIGIN_RE = r"^https?://(?:localhost|127\.0\.0\.1)(?::\d+)?$"


def _env(*names: str) -> str:
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


def _int_env(name: str, default: int) -> int:
    raw = _env(name)
    return int(raw) if raw.isdigit() else default


def _data_dir() -> Path:
    raw = _env("AGENT_DATA_DIR") or _env("WIREUP_DATA_DIR")
    return Path(raw).expanduser() if raw else DEFAULT_DATA_DIR


def _persisted_secret(data_dir: Path) -> str:
    """Stable session secret even if the platform forgets to provide one."""
    current = _env("AGENT_ADMIN_SECRET")
    if current:
        return current
    path = data_dir / "agent-admin-secret.txt"
    try:
        existing = path.read_text(encoding="utf-8").strip()
        if len(existing) >= 32:
            return existing
    except OSError:
        pass
    value = secrets.token_urlsafe(48)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value + "\n", encoding="utf-8")
    except OSError:
        pass
    return value


def _accounts_file(data_dir: Path) -> Path:
    raw = _env("AGENT_ACCOUNTS_FILE")
    return Path(raw).expanduser() if raw else data_dir / "accounts.json"


def create_app() -> FastAPI:
    data_dir = _data_dir()
    accounts_path = _accounts_file(data_dir)
    admin_email = normalize_email(_env("AGENT_ADMIN_EMAIL", "ADMIN_EMAIL") or "admin@wireup.local")
    admin_password = _env("AGENT_ADMIN_PASSWORD", "ADMIN_PASSWORD")
    secret = _persisted_secret(data_dir)
    hours = max(1, _int_env("AGENT_SESSION_HOURS", 12))

    raw_origins = _env("AGENT_ALLOWED_ORIGINS")
    origins = (
        tuple(item.strip().rstrip("/") for item in raw_origins.split(",") if item.strip() and item.strip() != "*")
        if raw_origins
        else DEFAULT_ORIGINS
    )
    raw_samesite = _env("AGENT_COOKIE_SAMESITE").lower()
    cookie_samesite = raw_samesite if raw_samesite in {"auto", "lax", "none", "strict"} else "auto"
    cookie_secure = _env("AGENT_COOKIE_SECURE").lower() in {"1", "true", "yes", "on"}

    settings = type(
        "AuthGateSettings",
        (),
        {
            "admin_secret": secret,
            "session_hours": hours,
            "allowed_origins": origins,
            "allow_origin_regex": _env("AGENT_ALLOW_ORIGIN_REGEX") or LOOPBACK_ORIGIN_RE,
            "cookie_samesite": cookie_samesite,
            "cookie_secure": cookie_secure,
        },
    )()

    accounts = Accounts(accounts_path)
    if admin_password:
        accounts.bootstrap(admin_email, admin_password)
    require_user, require_admin = build_auth(settings, accounts)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield

    app = FastAPI(title="WireUp Account Gate", version=VERSION, lifespan=lifespan)
    app.state.accounts = accounts
    app.state.settings = settings
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(origins),
        allow_origin_regex=settings.allow_origin_regex,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

    # ---- cookie / redirect helpers (mirror the local agent) -----------------

    def secure_cookies(request: Request) -> bool:
        forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        return (
            request.url.scheme == "https"
            or forwarded == "https"
            or settings.cookie_secure
        )

    def cookie_samesite(request: Request) -> str:
        if settings.cookie_samesite == "auto":
            return "none" if secure_cookies(request) else "lax"
        return settings.cookie_samesite

    def allowed_origin(origin: str) -> bool:
        value = str(origin or "").strip().rstrip("/")
        if not value:
            return False
        if value in {item.rstrip("/") for item in settings.allowed_origins}:
            return True
        try:
            return bool(re.fullmatch(settings.allow_origin_regex, value))
        except re.error:
            return False

    def safe_redirect(value: Any) -> str:
        raw = str(value or "").strip()
        if not raw:
            return "/"
        if raw.startswith("/") and not raw.startswith("//"):
            return raw
        try:
            parsed = urlsplit(raw)
        except ValueError:
            return "/"
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return "/"
        origin = f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
        return raw if allowed_origin(origin) else "/"

    def login_redirect(next_path: str = "/admin") -> RedirectResponse:
        target = next_path if next_path.startswith("/") and not next_path.startswith("//") else "/admin"
        return RedirectResponse(url=f"/login?next={quote(target, safe='')}", status_code=303)

    def set_session_cookie(response: Response, request: Request, session: str) -> None:
        response.set_cookie(
            SESSION_COOKIE,
            session,
            httponly=True,
            samesite=cookie_samesite(request),
            secure=secure_cookies(request),
            max_age=settings.session_hours * 3600,
            path="/",
        )

    # ---- pages --------------------------------------------------------------

    @app.get("/login", response_class=HTMLResponse)
    async def login_page() -> str:
        return LOGIN_PAGE

    @app.get("/", response_class=HTMLResponse, response_model=None)
    async def index(request: Request) -> Response:
        try:
            await require_user(request)
        except HTTPException:
            return login_redirect("/admin")
        return RedirectResponse(url="/admin", status_code=303)

    @app.get("/admin", response_class=HTMLResponse, response_model=None)
    async def admin_page(request: Request) -> Response:
        try:
            await require_user(request)
        except HTTPException:
            return login_redirect("/admin")
        return HTMLResponse(ADMIN_PAGE)

    # ---- status -------------------------------------------------------------

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "service": ROLE,
            "version": VERSION,
            "auth": "email_password",
            "remote_auth_url": None,
            "accounts": len(accounts.list()),
            "tools": 0,
            "mcp": {"connected": False, "tools": 0},
            "model": {"provider": "none", "model": None, "error": None},
            "workspace": None,
        }

    @app.get("/api/info")
    async def info() -> dict[str, Any]:
        return {
            "version": VERSION,
            "service": ROLE,
            "role": "account-verification",
            "agents": [],
            "tool_count": 0,
            "mcp": {"connected": False, "tools": 0},
            "provider": {"provider": "none", "model": None},
            "auth": "email_password",
            "remote_auth_url": None,
        }

    # ---- auth ---------------------------------------------------------------

    @app.post("/api/login")
    async def login(body: dict[str, Any], request: Request, response: Response) -> dict[str, Any]:
        email = normalize_email(str(body.get("email") or ""))
        password = str(body.get("password") or "")
        account = accounts.authenticate(email, password)
        if account is None:
            raise HTTPException(status_code=401, detail="invalid email or password")
        session = issue_session(settings.admin_secret, account, settings.session_hours)
        set_session_cookie(response, request, session)
        accounts.touch_login(account)
        return {
            "ok": True,
            "user": account.public(),
            "expires_in": settings.session_hours * 3600,
            "redirect_to": safe_redirect(body.get("next")),
        }

    @app.post("/api/logout")
    async def logout(request: Request, response: Response) -> dict[str, Any]:
        response.delete_cookie(
            SESSION_COOKIE,
            path="/",
            samesite=cookie_samesite(request),
            secure=secure_cookies(request),
        )
        return {"ok": True}

    @app.get("/api/me")
    async def me(identity: Identity = Depends(require_user)) -> dict[str, Any]:
        return {
            "id": identity.id,
            "email": identity.email,
            "name": identity.label,
            "admin": identity.admin,
        }

    # ---- admin: approve / disable accounts ---------------------------------

    @app.get("/api/admin/users")
    async def list_users(_: Identity = Depends(require_admin)) -> dict[str, Any]:
        return {"users": accounts.list()}

    @app.post("/api/admin/users")
    async def add_user(body: dict[str, Any], _: Identity = Depends(require_admin)) -> dict[str, Any]:
        try:
            user = accounts.add(
                str(body.get("email") or ""),
                str(body.get("password") or ""),
                str(body.get("name") or ""),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "user": user}

    @app.patch("/api/admin/users/{account_id}")
    async def update_user(
        account_id: str, body: dict[str, Any], _: Identity = Depends(require_admin)
    ) -> dict[str, Any]:
        active: bool | None = None
        if "active" in body:
            active = str(body["active"]).strip().lower() in {"1", "true", "yes", "on"}
        user = accounts.update(account_id, active=active, name=body.get("name"))
        if user is None:
            raise HTTPException(status_code=404, detail="account not found")
        return {"ok": True, "user": user}

    @app.post("/api/admin/users/{account_id}/password")
    async def reset_password(
        account_id: str, body: dict[str, Any], _: Identity = Depends(require_admin)
    ) -> dict[str, Any]:
        try:
            validate_password(str(body.get("password") or ""))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        user = accounts.set_password(account_id, str(body.get("password") or ""))
        if user is None:
            raise HTTPException(status_code=404, detail="account not found")
        return {"ok": True, "user": user}

    @app.delete("/api/admin/users/{account_id}")
    async def remove_user(account_id: str, _: Identity = Depends(require_admin)) -> dict[str, Any]:
        if not accounts.remove(account_id):
            raise HTTPException(status_code=404, detail="account not found or cannot be removed")
        return {"ok": True}

    return app
