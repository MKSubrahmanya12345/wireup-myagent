"""Thin proxy from the WireUp backend to a real local OpenCode server.

WireUp does not reimplement OpenCode. These routes only authenticate, forward,
and stream responses. MCP callbacks remain on /api/mcp/http.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse

from backend.wireup.agent.agent_box import _event_frame, _normalize_opencode_event, _relevant
from backend.wireup.agent.local_opencode import local_opencode

logger = logging.getLogger("wireup.local_opencode_proxy")

router = APIRouter(prefix="/api/local-opencode", tags=["local-opencode"])

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-encoding",
    "content-length",
    "host",
    "authorization",
    "accept-encoding",
}


def _forward_headers(request: Request) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, value in request.headers.items():
        if key.lower() in HOP_BY_HOP:
            continue
        headers[key] = value
    return headers


def _require_loopback(request: Request) -> None:
    """This route can execute shell commands, so never expose it off-box."""
    host = request.client.host if request.client else ""
    if host not in {"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1", "testclient"}:
        raise HTTPException(
            status_code=403,
            detail="Local OpenCode is only available from this machine.",
        )


def _tool_name(event: dict[str, Any], tool_names: dict[str, str]) -> dict[str, Any]:
    """OpenCode 2.x only carries the tool name on `tool.input.started`.

    Later `tool.called` / `tool.success` frames use the same call id without a
    name, so remember it for the lifetime of this stream and put it back.
    """
    data = event.get("data")
    if not isinstance(data, dict):
        return event
    call_id = data.get("id")
    name = data.get("name")
    if isinstance(call_id, str) and isinstance(name, str) and name.strip():
        tool_names[call_id] = name.strip()
        if len(tool_names) > 1000:
            tool_names.clear()
            tool_names[call_id] = name.strip()
    elif isinstance(call_id, str) and call_id in tool_names:
        data = {**data, "name": tool_names[call_id]}
        return {**event, "data": data}
    return event


def _normalize_stream_event(event: dict[str, Any], tool_names: dict[str, str]) -> dict | None:
    if not isinstance(event, dict):
        return None
    kind = event.get("type")
    data = event.get("data") if isinstance(event.get("data"), dict) else {}

    # Show the tool card as soon as the model starts emitting its arguments,
    # instead of waiting for the whole call to be parsed.
    if kind == "session.tool.input.started":
        call_id = data.get("id")
        name = data.get("name")
        if not isinstance(call_id, str) or not isinstance(name, str) or not name.strip():
            return None
        tool_names[call_id] = name.strip()
        return {
            "type": "message.part.updated",
            "properties": {
                "sessionID": data.get("sessionID"),
                "messageID": data.get("assistantMessageID"),
                "part": {
                    "id": call_id,
                    "type": "tool",
                    "tool": name.strip(),
                    "state": {"status": "running"},
                },
            },
        }

    if kind in ("session.tool.called", "session.tool.success", "session.tool.failed"):
        event = _tool_name(event, tool_names)

    return _normalize_opencode_event(event)


@router.get("/status")
async def status(request: Request) -> dict[str, Any]:
    _require_loopback(request)
    health = await local_opencode.ensure_running()
    return {"ok": health.get("ok", False), **health}


@router.get("/event")
async def event_stream(
    request: Request,
    sessionID: str | None = Query(default=None),
) -> StreamingResponse:
    """Normalize OpenCode's native event stream into WireUp's stable chat events."""
    _require_loopback(request)

    async def streamer():
        health = await local_opencode.ensure_running()
        if not health.get("ok"):
            yield _event_frame({
                "type": "bridge.error",
                "properties": {
                    "sessionID": sessionID,
                    "message": "Local OpenCode is not available. Start it or install it, then retry.",
                },
            })
            return

        tool_names: dict[str, str] = {}
        headers = {"accept": "text/event-stream"}
        try:
            async with httpx.AsyncClient(timeout=None, auth=local_opencode.auth()) as client:
                async with client.stream(
                    "GET",
                    f"{local_opencode.base_url}/api/event",
                    headers=headers,
                ) as response:
                    if response.status_code != 200:
                        yield _event_frame({
                            "type": "bridge.error",
                            "properties": {
                                "sessionID": sessionID,
                                "message": f"OpenCode event stream returned HTTP {response.status_code}.",
                            },
                        })
                        return
                    buffer = ""
                    async for chunk in response.aiter_text():
                        if await request.is_disconnected():
                            break
                        buffer += chunk
                        while "\n\n" in buffer:
                            frame, buffer = buffer.split("\n\n", 1)
                            data = "\n".join(
                                line[6:] for line in frame.split("\n") if line.startswith("data: ")
                            )
                            if not data:
                                continue
                            try:
                                event = json.loads(data)
                            except json.JSONDecodeError:
                                continue
                            normalized = _normalize_stream_event(event, tool_names)
                            if normalized is None:
                                continue
                            if sessionID and not _relevant(normalized, sessionID):
                                continue
                            yield _event_frame(normalized)
        except httpx.HTTPError as exc:
            logger.warning("Local OpenCode event stream failed: %s", exc)
            yield _event_frame({
                "type": "bridge.error",
                "properties": {
                    "sessionID": sessionID,
                    "message": f"OpenCode event stream failed: {exc}",
                },
            })

    return StreamingResponse(
        streamer(),
        media_type="text/event-stream",
        headers={
            "cache-control": "no-cache",
            "connection": "keep-alive",
            "x-accel-buffering": "no",
        },
    )


@router.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
async def proxy(path: str, request: Request) -> Response:
    _require_loopback(request)
    health = await local_opencode.ensure_running()
    if not health.get("ok"):
        return Response(
            content=json.dumps({
                "ok": False,
                "state": health.get("state"),
                "detail": "Local OpenCode is not available.",
            }),
            status_code=503,
            media_type="application/json",
        )

    # The public client uses /api/local-opencode/session, while OpenCode's HTTP
    # surface is /api/session. Accept either form so direct debugging stays easy.
    suffix = path[4:] if path.startswith("api/") else path
    target_path = "/api/" + suffix
    if request.url.query:
        target_path = target_path + "?" + request.url.query

    body = await request.body()
    headers = _forward_headers(request)
    wants_stream = "text/event-stream" in (request.headers.get("accept") or "")

    if wants_stream:
        async def streamer():
            async with httpx.AsyncClient(timeout=None, auth=local_opencode.auth()) as client:
                async with client.stream(
                    request.method,
                    f"{local_opencode.base_url}{target_path}",
                    content=body if body else None,
                    headers=headers,
                ) as response:
                    async for chunk in response.aiter_bytes():
                        yield chunk

        return StreamingResponse(
            streamer(),
            media_type="text/event-stream",
            headers={"cache-control": "no-cache", "x-accel-buffering": "no"},
        )

    try:
        async with httpx.AsyncClient(timeout=120.0, auth=local_opencode.auth()) as client:
            response = await client.request(
                request.method,
                f"{local_opencode.base_url}{target_path}",
                content=body if body else None,
                headers=headers,
            )
    except Exception as exc:  # noqa: BLE001
        logger.exception("Local OpenCode proxy failed: %s", exc)
        return Response(
            content='{"ok":false,"detail":"Proxy error."}',
            status_code=502,
            media_type="application/json",
        )

    response_headers = {
        key: value
        for key, value in response.headers.items()
        if key.lower() not in HOP_BY_HOP and key.lower() != "content-type"
    }
    return Response(
        content=response.content,
        status_code=response.status_code,
        headers=response_headers,
        media_type=response.headers.get("content-type"),
    )
