"""HTTP service: plain UI, OpenCode-style session API, and OpenAI-compatible endpoint."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
import uuid
import re
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from urllib.parse import quote, urlsplit

from .admin import (
    SESSION_COOKIE,
    Accounts,
    Identity,
    build_auth,
    issue_session,
    validate_password,
)
from .remote_auth import build_remote_auth, issue_remote_session, remote_login
from .admin_ui import ADMIN_PAGE
from .config import Settings, normalize_email
from .login_ui import LOGIN_PAGE
from .providers import build_model, provider_status
from .runtime import AgentRuntime
from .tools.context import PermissionPolicy, ToolContext
from .tools.mcp import MCPManager
from .tools.registry import ToolRegistry
from .ui import PAGE


class AgentApp:
    def __init__(self) -> None:
        self.settings = Settings.from_env()
        
        # Use remote auth if configured, otherwise local accounts.
        self.remote_auth_url = self.settings.remote_auth_url
        if self.remote_auth_url:
            self.accounts = None
            self.require_user, self.require_admin = build_remote_auth(
                self.settings, self.remote_auth_url
            )
        else:
            self.accounts = Accounts(self.settings.accounts_path)
            admin_password = self.settings.admin_password
            if not admin_password:
                # Fail closed, but make the one-time initial password discoverable.
                import secrets

                admin_password = secrets.token_urlsafe(18)
                print(
                    "AGENT_ADMIN_PASSWORD was not set. Generated initial password for "
                    f"{self.settings.admin_email}: {admin_password}",
                    flush=True,
                )
            self.accounts.bootstrap(self.settings.admin_email, admin_password)
            self.require_user, self.require_admin = build_auth(self.settings, self.accounts)
        
        self.session_owners: dict[str, str] = {}
        self.ctx = ToolContext(settings=self.settings, permissions=PermissionPolicy())
        self.mcp = MCPManager(self.settings, self.ctx)
        self.registry = ToolRegistry(self.settings, self.ctx, self.mcp)
        self.model: Any = None
        self.model_error = ""
        self.runtime: AgentRuntime | None = None

    async def startup(self) -> None:
        # Render starts the agent before its backend may be ready. MCP is an
        # optional tool source at boot: the watcher retries every 30s, and
        # /health must stay available while WireUp is unreachable.
        try:
            await self.mcp.connect()
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            self.mcp.connected = False
            self.mcp.last_error = f"{type(exc).__name__}: {exc}"
        try:
            await self.mcp.start_watcher()
        except Exception as exc:
            self.mcp.last_error = self.mcp.last_error or f"watcher: {type(exc).__name__}: {exc}"
        try:
            self.model = build_model(self.settings)
        except Exception as exc:
            self.model_error = f"{type(exc).__name__}: {exc}"
            from langchain_openai import ChatOpenAI
            self.model = ChatOpenAI(model=self.settings.openai_model, api_key="unset",
                                    base_url=self.settings.openai_base_url or None)
        await self.registry.build()
        self.runtime = AgentRuntime(self.settings, self.ctx, self.registry, self.model)
        await self.runtime.initialize()
        # If MCP came up before the runtime existed, make sure the graphs use
        # it; otherwise the watcher's reconnect callback repairs this later.
        self.mcp.on_connected = self.runtime.refresh
        if self.mcp.connected and not any(
            tool.name.startswith("wireup_") for tool in self.registry.tools
        ):
            await self.runtime.refresh()

    async def shutdown(self) -> None:
        await self.mcp.close()


agent_app = AgentApp()


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    await agent_app.startup()
    try:
        yield
    finally:
        await agent_app.shutdown()


app = FastAPI(title="WireUp LangGraph Agent", version="3.0.0", lifespan=lifespan)
# Cookie auth needs an explicit origin list; a wildcard cannot be combined with
# Access-Control-Allow-Credentials in a browser.
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(agent_app.settings.allowed_origins),
    # The packaged launcher runs its UI on a random loopback port, which cannot
    # be listed ahead of time. Keep credentials on and match those origins by
    # regex instead of using a wildcard (browsers reject wildcard + cookies).
    allow_origin_regex=agent_app.settings.allow_origin_regex,
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=True,
)


def _runtime() -> AgentRuntime:
    if agent_app.runtime is None:
        raise RuntimeError("agent is still starting")
    return agent_app.runtime


async def _check_session(session_id: str, identity: Identity) -> None:
    """Bind each session to the person who first used it."""
    owner = agent_app.session_owners.get(session_id)
    if owner is None:
        if session_id in _runtime().sessions:
            # Older, unowned sessions are not claimed automatically: that would
            # let anyone guess an ID and inherit someone else's conversation.
            raise HTTPException(status_code=404, detail="session not found")
        agent_app.session_owners[session_id] = identity.id
    elif owner != identity.id and not identity.admin:
        raise HTTPException(status_code=404, detail="session not found")
    # An admin may inspect someone else's chat, but only the owning account may
    # bind its workspace tools.
    if owner is None or owner == identity.id:
        if not await agent_app.mcp.bind_session(session_id, identity.email, identity.label):
            raise HTTPException(503, detail='could not bind this session to your WireUp account')


def _visible_sessions(identity: Identity) -> list[Any]:
    sessions = []
    for session_id, session in _runtime().sessions.items():
        owner = agent_app.session_owners.get(session_id)
        if identity.admin or owner == identity.id:
            sessions.append(session)
    return sessions


def _secure_cookies(request: Request) -> bool:
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return (
        request.url.scheme == "https"
        or forwarded == "https"
        or os.getenv("AGENT_COOKIE_SECURE", "").lower() in {"1", "true", "yes", "on"}
    )


def _login_redirect(next_path: str = "/") -> RedirectResponse:
    target = next_path if next_path.startswith("/") and not next_path.startswith("//") else "/"
    return RedirectResponse(url=f"/login?next={quote(target, safe='')}", status_code=303)


def _allowed_origin(origin: str) -> bool:
    """Hosted frontend origins plus any packaged launcher's loopback port."""
    value = str(origin or "").strip().rstrip("/")
    if not value:
        return False
    if value in {item.rstrip("/") for item in agent_app.settings.allowed_origins}:
        return True
    try:
        return bool(re.fullmatch(agent_app.settings.allow_origin_regex, value))
    except re.error:
        return False


def _safe_redirect(value: Any, _request: Request) -> str:
    """Only allow a relative path or a configured frontend/launcher origin."""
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
    target_origin = f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
    return raw if _allowed_origin(target_origin) else "/"


def _cookie_samesite(request: Request) -> str:
    configured = agent_app.settings.cookie_samesite
    # Hosted HTTPS deployments are cross-site for the packaged launcher; local
    # HTTP development must stay Lax because None requires Secure.
    return "none" if configured == "auto" and _secure_cookies(request) else (
        "lax" if configured == "auto" else configured
    )


def _set_session_cookie(response: Response, request: Request, session: str) -> None:
    max_age = agent_app.settings.session_hours * 3600
    response.set_cookie(
        SESSION_COOKIE,
        session,
        httponly=True,
        samesite=_cookie_samesite(request),
        secure=_secure_cookies(request),
        max_age=max_age,
        path="/",
    )


@app.get("/login", response_class=HTMLResponse)
async def login_page() -> str:
    return LOGIN_PAGE


@app.get("/", response_class=HTMLResponse, response_model=None)
async def index(request: Request) -> HTMLResponse | RedirectResponse:
    try:
        await agent_app.require_user(request)
    except HTTPException:
        return _login_redirect("/")
    return HTMLResponse(PAGE)


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "ok": True,
        "mcp": await agent_app.mcp.status(),
        "model": provider_status(agent_app.settings),
        "model_error": agent_app.model_error or None,
        "tools": len(agent_app.registry.tools),
        "sessions": len(_runtime().sessions) if agent_app.runtime else 0,
        "workspace": str(agent_app.ctx.workspace),
        "auth": "remote" if agent_app.remote_auth_url else "email_password",
        "remote_auth_url": agent_app.remote_auth_url or None,
        "accounts": len(agent_app.accounts.list()) if agent_app.accounts else None,
    }


@app.get("/api/info")
async def info() -> dict[str, Any]:
    return {
        "version": "3.0.0",
        "agent": "build",
        "agents": ["build", "plan", "explore", "general", "verify"],
        "mcp": await agent_app.mcp.status(),
        "provider": provider_status(agent_app.settings),
        "tool_count": len(agent_app.registry.tools),
        "auth": "remote" if agent_app.remote_auth_url else "email_password",
        "remote_auth_url": agent_app.remote_auth_url or None,
    }


@app.get("/admin", response_class=HTMLResponse, response_model=None)
async def admin_page(request: Request) -> HTMLResponse | RedirectResponse:
    if agent_app.remote_auth_url:
        # Accounts are managed on the hosted service; keep one source of truth.
        return RedirectResponse(url=f"{agent_app.remote_auth_url}/admin", status_code=303)
    try:
        await agent_app.require_user(request)
    except HTTPException:
        return _login_redirect("/admin")
    return HTMLResponse(ADMIN_PAGE)


@app.post("/api/login")
async def login(body: dict[str, Any], request: Request, response: Response) -> dict[str, Any]:
    email = normalize_email(str(body.get("email") or ""))
    password = str(body.get("password") or "")
    if agent_app.remote_auth_url:
        result = await remote_login(email, password, agent_app.remote_auth_url)
        if result.identity is None:
            raise HTTPException(status_code=result.status or 401, detail=result.error)
        session = issue_remote_session(
            agent_app.settings.admin_secret,
            result.identity,
            result.upstream_token,
            result.upstream_cookie or SESSION_COOKIE,
            agent_app.settings.session_hours,
        )
        _set_session_cookie(response, request, session)
        return {
            "ok": True,
            "user": result.user,
            "expires_in": agent_app.settings.session_hours * 3600,
            "redirect_to": _safe_redirect(body.get("next"), request),
        }
    if agent_app.accounts is None:
        raise HTTPException(status_code=503, detail="Account storage is unavailable.")
    account = agent_app.accounts.authenticate(email, password)
    if account is None:
        raise HTTPException(status_code=401, detail="invalid email or password")
    session = issue_session(agent_app.settings.admin_secret, account, agent_app.settings.session_hours)
    _set_session_cookie(response, request, session)
    agent_app.accounts.touch_login(account)
    return {
        "ok": True,
        "user": account.public(),
        "expires_in": agent_app.settings.session_hours * 3600,
        "redirect_to": _safe_redirect(body.get("next"), request),
    }


@app.post("/api/logout")
async def logout(request: Request, response: Response) -> dict[str, Any]:
    response.delete_cookie(
        SESSION_COOKIE,
        path="/",
        samesite=_cookie_samesite(request),
        secure=_secure_cookies(request),
    )
    return {"ok": True}


@app.get("/api/me")
async def me(identity: Identity = Depends(agent_app.require_user)) -> dict[str, Any]:
    return {
        "id": identity.id,
        "email": identity.email,
        "name": identity.label,
        "admin": identity.admin,
    }


@app.get("/api/admin/users")
async def list_users(_: Identity = Depends(agent_app.require_admin)) -> dict[str, Any]:
    if agent_app.accounts is None:
        raise HTTPException(status_code=404, detail="Accounts are managed by the hosted service.")
    return {"users": agent_app.accounts.list()}


@app.post("/api/admin/users")
async def add_user(body: dict[str, Any], _: Identity = Depends(agent_app.require_admin)) -> dict[str, Any]:
    if agent_app.accounts is None:
        raise HTTPException(status_code=404, detail="Accounts are managed by the hosted service.")
    try:
        user = agent_app.accounts.add(
            str(body.get("email") or ""),
            str(body.get("password") or ""),
            str(body.get("name") or ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "user": user}


@app.patch("/api/admin/users/{account_id}")
async def update_user(
    account_id: str, body: dict[str, Any], _: Identity = Depends(agent_app.require_admin)
) -> dict[str, Any]:
    if agent_app.accounts is None:
        raise HTTPException(status_code=404, detail="Accounts are managed by the hosted service.")
    active: bool | None = None
    if "active" in body:
        active = str(body["active"]).strip().lower() in {"1", "true", "yes", "on"}
    user = agent_app.accounts.update(account_id, active=active, name=body.get("name"))
    if user is None:
        raise HTTPException(status_code=404, detail="account not found")
    return {"ok": True, "user": user}


@app.post("/api/admin/users/{account_id}/password")
async def reset_password(
    account_id: str, body: dict[str, Any], _: Identity = Depends(agent_app.require_admin)
) -> dict[str, Any]:
    if agent_app.accounts is None:
        raise HTTPException(status_code=404, detail="Accounts are managed by the hosted service.")
    try:
        validate_password(str(body.get("password") or ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    user = agent_app.accounts.set_password(account_id, str(body.get("password") or ""))
    if user is None:
        raise HTTPException(status_code=404, detail="account not found")
    return {"ok": True, "user": user}


@app.delete("/api/admin/users/{account_id}")
async def remove_user(account_id: str, _: Identity = Depends(agent_app.require_admin)) -> dict[str, Any]:
    if agent_app.accounts is None:
        raise HTTPException(status_code=404, detail="Accounts are managed by the hosted service.")
    if not agent_app.accounts.remove(account_id):
        raise HTTPException(status_code=404, detail="account not found or cannot be removed")
    return {"ok": True}


@app.get("/api/tools")
async def tools(_: Identity = Depends(agent_app.require_user)) -> dict[str, Any]:
    native = [tool.name for tool in agent_app.registry.tools if not tool.name.startswith("wireup_")]
    wireup = [tool.name for tool in agent_app.registry.tools if tool.name.startswith("wireup_")]
    return {"native": sorted(native), "wireup": sorted(wireup), "total": len(native) + len(wireup)}


@app.post("/api/mcp/reconnect")
async def reconnect(_: Identity = Depends(agent_app.require_admin)) -> dict[str, Any]:
    connected = await agent_app.mcp.connect()
    if connected:
        await _runtime().refresh()
    return {"connected": connected, "status": await agent_app.mcp.status()}


@app.get("/api/session")
async def list_sessions(identity: Identity = Depends(agent_app.require_user)) -> dict[str, Any]:
    return {
        "sessions": [
            {
                "id": session.id,
                "title": session.title,
                "agent": session.agent,
                "messages": len(session.messages),
                "active": bool(session.task and not session.task.done()),
            }
            for session in _visible_sessions(identity)
        ]
    }


@app.post("/api/session")
async def create_session(
    body: dict[str, Any] | None = None, identity: Identity = Depends(agent_app.require_user)
) -> dict[str, Any]:
    body = body or {}
    session = _runtime().create_session(body.get("sessionID"), body.get("agent", "build"))
    agent_app.session_owners[session.id] = identity.id
    await _check_session(session.id, identity)
    return {"id": session.id, "title": session.title, "agent": session.agent}


@app.get("/api/session/{session_id}")
async def get_session(
    session_id: str, identity: Identity = Depends(agent_app.require_user)
) -> dict[str, Any]:
    await _check_session(session_id, identity)
    session = _runtime().sessions.get(session_id)
    if not session:
        return JSONResponse({"detail": "not found"}, status_code=404)
    return {"id": session.id, "title": session.title, "messages": session.messages}


@app.post("/api/session/{session_id}/answer")
async def answer(
    session_id: str, body: dict[str, Any], identity: Identity = Depends(agent_app.require_user)
) -> dict[str, Any]:
    await _check_session(session_id, identity)
    return {"ok": await _runtime().answer_question(session_id, str(body.get("answer", "")))}


@app.post("/api/session/{session_id}/interrupt")
async def interrupt(session_id: str, identity: Identity = Depends(agent_app.require_user)) -> dict[str, Any]:
    await _check_session(session_id, identity)
    return {"ok": await _runtime().cancel(session_id)}


async def _stream(
    session_id: str, message: str, agent: str | None, identity: Identity,
    project_id: str | None = None,
) -> StreamingResponse:
    await _check_session(session_id, identity)
    runtime = _runtime()
    if project_id:
        session = runtime.sessions.get(session_id)
        if session is not None:
            session.project_id = project_id
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    cancelled = False

    async def sink(event: dict[str, Any]) -> None:
        nonlocal cancelled
        if event.get("type") == "cancelled":
            cancelled = True
        await queue.put(event)

    async def produce() -> None:
        try:
            await runtime.run(session_id, message, sink, agent, project_id=project_id)
        except asyncio.CancelledError:
            if not cancelled:
                await queue.put({"type": "cancelled", "session_id": session_id})
        except Exception as exc:
            await queue.put({"type": "error", "error": str(exc)})
        finally:
            await queue.put({"type": "done", "session_id": session_id, "text": ""})

    async def events() -> AsyncIterator[str]:
        task = asyncio.create_task(produce())
        try:
            while True:
                event = await queue.get()
                yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
                if event.get("type") == "done":
                    break
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(events(), media_type="text/event-stream")


@app.post("/api/chat")
async def chat(body: dict[str, Any], identity: Identity = Depends(agent_app.require_user)) -> StreamingResponse:
    session_id = str(body.get("session_id") or uuid.uuid4().hex)
    project_id = body.get("project_id")
    return await _stream(session_id, str(body.get("message", "")), body.get("agent"), identity, project_id)


@app.post("/api/session/{session_id}/message")
async def session_message(
    session_id: str, body: dict[str, Any], identity: Identity = Depends(agent_app.require_user)
) -> StreamingResponse:
    return await _stream(session_id, str(body.get("message", "")), body.get("agent"), identity, body.get("project_id"))


@app.get("/event")
async def global_events(_: Identity = Depends(agent_app.require_admin)) -> StreamingResponse:
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def sink(event: dict[str, Any]) -> None:
        await queue.put(event)

    runtime = _runtime()
    runtime.register_sink("global", sink)

    async def events() -> AsyncIterator[str]:
        try:
            while True:
                event = await queue.get()
                yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
        finally:
            runtime.unregister_sink("global")

    return StreamingResponse(events(), media_type="text/event-stream")


@app.get("/v1/models")
async def models(_: Identity = Depends(agent_app.require_user)) -> dict[str, Any]:
    return {"object": "list", "data": agent_app.settings.model_catalog()}


@app.post("/v1/chat/completions")
async def chat_completions(
    request: Request, identity: Identity = Depends(agent_app.require_user)
) -> Any:
    try:
        payload = await request.json()
    except ValueError:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    model_id = str(payload.get("model") or agent_app.settings.openai_model)
    requested = str(payload.get("user") or uuid.uuid4().hex)
    # OpenAI's `user` field is client-supplied, so scope it to the authenticated
    # person; otherwise one user could read another user's session by guessing it.
    session_id = f"{identity.id}-{hashlib.sha256(requested.encode('utf-8')).hexdigest()[:16]}"
    await _check_session(session_id, identity)
    prompt = ""
    for item in reversed(payload.get("messages") or []):
        if item.get("role") == "user":
            prompt = str(item.get("content", ""))
            break
    if not prompt:
        prompt = "Continue."
    created = int(time.time())
    completion_id = "chatcmpl-" + uuid.uuid4().hex[:12]

    if payload.get("stream"):
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        emitted = 0

        async def sink(event: dict[str, Any]) -> None:
            nonlocal emitted
            if event.get("type") == "token":
                emitted += 1
                await queue.put({"content": event.get("text", "")})
            elif event.get("type") == "tool_start":
                await queue.put({"content": f"\n[{event.get('name')}]\n"})
            elif event.get("type") == "error":
                await queue.put({"content": f"\n[error] {event.get('error')}\n"})

        async def produce() -> None:
            nonlocal emitted
            try:
                answer = await _runtime().run(session_id, prompt, sink)
                if emitted == 0:
                    await queue.put({"content": answer})
            except Exception as exc:
                await queue.put({"content": f"\n[error] {exc}\n"})
            await queue.put({"stop": True})

        async def stream() -> AsyncIterator[str]:
            task = asyncio.create_task(produce())
            try:
                while True:
                    item = await queue.get()
                    if item.get("stop"):
                        break
                    chunk = {
                        "id": completion_id, "object": "chat.completion.chunk",
                        "created": created, "model": model_id,
                        "choices": [{
                            "index": 0,
                            "delta": {"role": "assistant", "content": item["content"]},
                            "finish_reason": None,
                        }],
                    }
                    yield "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"
                final = {
                    "id": completion_id, "object": "chat.completion.chunk",
                    "created": created, "model": model_id,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
                yield "data: " + json.dumps(final) + "\n\n"
                yield "data: [DONE]\n\n"
            finally:
                if not task.done():
                    task.cancel()

        return StreamingResponse(stream(), media_type="text/event-stream")

    answer = await _runtime().run(session_id, prompt)
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": model_id,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": answer},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def main() -> None:
    import uvicorn

    uvicorn.run(app, host=agent_app.settings.host, port=agent_app.settings.port, log_level="info")


if __name__ == "__main__":
    main()
