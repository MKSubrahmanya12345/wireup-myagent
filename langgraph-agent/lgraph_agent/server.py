"""HTTP service: plain UI, OpenCode-style session API, and OpenAI-compatible endpoint."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from .admin import (
    ADMIN_COOKIE,
    Allowlist,
    Identity,
    build_auth,
    issue_admin_session,
    secure_compare,
)
from .admin_ui import ADMIN_PAGE
from .config import Settings
from .providers import build_model, provider_status
from .runtime import AgentRuntime
from .tools.context import PermissionPolicy, ToolContext
from .tools.mcp import MCPManager
from .tools.registry import ToolRegistry
from .ui import PAGE


class AgentApp:
    def __init__(self) -> None:
        self.settings = Settings.from_env()
        self.allowlist = Allowlist(self.settings.allowlist_path)
        self.require_user, self.require_admin = build_auth(self.settings, self.allowlist)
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


app = FastAPI(title="WireUp LangGraph Agent", version="2.0.0", lifespan=lifespan)
_origins = [item.strip() for item in os.getenv("AGENT_ALLOWED_ORIGINS", "*").split(",") if item.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins or ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=False,
)


def _runtime() -> AgentRuntime:
    if agent_app.runtime is None:
        raise RuntimeError("agent is still starting")
    return agent_app.runtime


def _check_session(session_id: str, identity: Identity) -> None:
    """Bind each session to the person who first used it."""
    owner = agent_app.session_owners.get(session_id)
    if owner is None:
        if session_id in _runtime().sessions:
            # Older, unowned sessions are not claimed automatically: that would
            # let anyone guess an ID and inherit someone else's conversation.
            raise HTTPException(status_code=404, detail="session not found")
        agent_app.session_owners[session_id] = identity.id
        return
    if owner != identity.id and not identity.admin:
        raise HTTPException(status_code=404, detail="session not found")


def _visible_sessions(identity: Identity) -> list[Any]:
    sessions = []
    for session_id, session in _runtime().sessions.items():
        owner = agent_app.session_owners.get(session_id)
        if identity.admin or owner == identity.id:
            sessions.append(session)
    return sessions


def _secure_cookies(request: Request) -> bool:
    forwarded = request.headers.get("x-forwarded-proto", "").lower()
    return (
        request.url.scheme == "https"
        or forwarded == "https"
        or os.getenv("AGENT_COOKIE_SECURE", "").lower() in {"1", "true", "yes", "on"}
    )


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return PAGE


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
        "allowlist_enabled": agent_app.settings.allowlist_enabled,
        "allowed_users": len(agent_app.allowlist.list()),
    }


@app.get("/api/info")
async def info() -> dict[str, Any]:
    return {
        "version": "2.0.0",
        "agent": "build",
        "agents": ["build", "plan", "explore", "general", "verify"],
        "mcp": await agent_app.mcp.status(),
        "provider": provider_status(agent_app.settings),
        "tool_count": len(agent_app.registry.tools),
    }


@app.get("/admin", response_class=HTMLResponse)
async def admin_page() -> str:
    return ADMIN_PAGE


@app.get("/api/admin/session")
async def admin_session(identity: Identity = Depends(agent_app.require_admin)) -> dict[str, Any]:
    return {"ok": True, "admin": True, "source": identity.source}


@app.post("/api/admin/login")
async def admin_login(body: dict[str, Any], request: Request, response: Response) -> dict[str, Any]:
    supplied = str(body.get("password") or body.get("token") or "").strip()
    password_ok = agent_app.settings.admin_password and secure_compare(
        supplied, agent_app.settings.admin_password
    )
    token_ok = agent_app.settings.admin_token and secure_compare(supplied, agent_app.settings.admin_token)
    if not (password_ok or token_ok):
        raise HTTPException(status_code=401, detail="invalid admin credentials")
    hours = agent_app.settings.admin_session_hours
    session = issue_admin_session(agent_app.settings.admin_secret, hours)
    response.set_cookie(
        ADMIN_COOKIE,
        session,
        httponly=True,
        samesite="lax",
        secure=_secure_cookies(request),
        max_age=max(1, hours) * 3600,
        path="/",
    )
    return {"ok": True, "token": session, "expires_in": max(1, hours) * 3600}


@app.post("/api/admin/logout")
async def admin_logout(response: Response) -> dict[str, Any]:
    response.delete_cookie(ADMIN_COOKIE, path="/")
    return {"ok": True}


@app.get("/api/admin/allowlist")
async def list_allowlist(_: Identity = Depends(agent_app.require_admin)) -> dict[str, Any]:
    return {"enabled": agent_app.settings.allowlist_enabled, "users": agent_app.allowlist.list()}


@app.post("/api/admin/allowlist")
async def add_allowlist(body: dict[str, Any], _: Identity = Depends(agent_app.require_admin)) -> dict[str, Any]:
    identity = str(body.get("identity") or body.get("email") or "").strip()
    name = str(body.get("name") or "").strip()
    supplied_token = str(body.get("token") or "").strip()
    try:
        entry, token = agent_app.allowlist.add(identity, name, supplied_token)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "user": entry, "token": token}


@app.patch("/api/admin/allowlist/{entry_id}")
async def update_allowlist(
    entry_id: str, body: dict[str, Any], _: Identity = Depends(agent_app.require_admin)
) -> dict[str, Any]:
    active: bool | None = None
    if "active" in body:
        active = str(body["active"]).strip().lower() in {"1", "true", "yes", "on"}
    entry = agent_app.allowlist.update(entry_id, active=active, name=body.get("name"))
    if entry is None:
        raise HTTPException(status_code=404, detail="allowlist entry not found")
    return {"ok": True, "user": entry}


@app.post("/api/admin/allowlist/{entry_id}/rotate")
async def rotate_token(entry_id: str, _: Identity = Depends(agent_app.require_admin)) -> dict[str, Any]:
    result = agent_app.allowlist.rotate(entry_id)
    if result is None:
        raise HTTPException(status_code=404, detail="allowlist entry not found")
    entry, token = result
    return {"ok": True, "user": entry, "token": token}


@app.delete("/api/admin/allowlist/{entry_id}")
async def remove_allowlist(entry_id: str, _: Identity = Depends(agent_app.require_admin)) -> dict[str, Any]:
    if not agent_app.allowlist.remove(entry_id):
        raise HTTPException(status_code=404, detail="allowlist entry not found")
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
        await agent_app.registry.rebuild()
        await _runtime().initialize()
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
    return {"id": session.id, "title": session.title, "agent": session.agent}


@app.get("/api/session/{session_id}")
async def get_session(
    session_id: str, identity: Identity = Depends(agent_app.require_user)
) -> dict[str, Any]:
    _check_session(session_id, identity)
    session = _runtime().sessions.get(session_id)
    if not session:
        return JSONResponse({"detail": "not found"}, status_code=404)
    return {"id": session.id, "title": session.title, "messages": session.messages}


@app.post("/api/session/{session_id}/answer")
async def answer(
    session_id: str, body: dict[str, Any], identity: Identity = Depends(agent_app.require_user)
) -> dict[str, Any]:
    _check_session(session_id, identity)
    return {"ok": await _runtime().answer_question(session_id, str(body.get("answer", "")))}


@app.post("/api/session/{session_id}/interrupt")
async def interrupt(session_id: str, identity: Identity = Depends(agent_app.require_user)) -> dict[str, Any]:
    _check_session(session_id, identity)
    return {"ok": await _runtime().cancel(session_id)}


async def _stream(
    session_id: str, message: str, agent: str | None, identity: Identity
) -> StreamingResponse:
    _check_session(session_id, identity)
    runtime = _runtime()
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    cancelled = False

    async def sink(event: dict[str, Any]) -> None:
        nonlocal cancelled
        if event.get("type") == "cancelled":
            cancelled = True
        await queue.put(event)

    async def produce() -> None:
        try:
            await runtime.run(session_id, message, sink, agent)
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
    return await _stream(session_id, str(body.get("message", "")), body.get("agent"), identity)


@app.post("/api/session/{session_id}/message")
async def session_message(
    session_id: str, body: dict[str, Any], identity: Identity = Depends(agent_app.require_user)
) -> StreamingResponse:
    return await _stream(session_id, str(body.get("message", "")), body.get("agent"), identity)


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
    _check_session(session_id, identity)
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
