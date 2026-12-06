"""Local MCP bridge endpoints for the WireUp backend.

The stdio MCP server is intentionally thin: it forwards tool calls here so that
circuit mutations, compilation and browser-runtime observation all run in the
same process as the web app.

Access is local-only by default. In production, the normal SecurityMiddleware
bearer guard still applies; an optional WIREUP_MCP_TOKEN can also be supplied by
the stdio bridge.
"""

from __future__ import annotations

import hmac
import os

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from backend.wireup.hardware.hardware import local_connection
from backend.wireup.agent.mcp_tools import (
    INSTRUCTIONS,
    MCPRegistry,
    TOOL_DEFINITIONS,
    error_payload,
    success_payload,
)
from backend.wireup.agent.tools import scoped_tool_definitions

router = APIRouter(prefix='/api/mcp', tags=['mcp'])
registry = MCPRegistry()


def _mcp_tokens() -> list[str]:
    tokens = [
        os.getenv('WIREUP_MCP_TOKEN', '').strip(),
        os.getenv('WIREUP_ACCESS_TOKEN', '').strip(),
    ]
    return [t for t in dict.fromkeys(tokens) if t]


async def require_local_or_token(request: Request):
    """Allow loopback callers or a matching MCP/access bearer token."""
    if local_connection(request):
        return
    authorization = request.headers.get('authorization', '')
    for token in _mcp_tokens():
        if hmac.compare_digest(authorization, f'Bearer {token}'):
            return
    raise HTTPException(403, 'MCP bridge requires a local connection or a valid MCP token.')


class MCPCall(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    arguments: dict = Field(default_factory=dict)
    session_id: str | None = Field(default=None, max_length=200)


class MCPReset(BaseModel):
    session_id: str | None = Field(default=None, max_length=200)


class HostedSessionBind(BaseModel):
    session_id: str = Field(min_length=1, max_length=120)
    email: str = Field(min_length=1, max_length=255)
    label: str | None = Field(default=None, max_length=255)


@router.post('/bind-session', dependencies=[Depends(require_local_or_token)])
async def bind_hosted_session(payload: HostedSessionBind):
    """Bind the local agent's signed-in conversation to a backend user."""
    from backend.wireup.agent.agent_threads import bind_hosted_session as bind
    owner = await bind(payload.session_id, payload.email, payload.label)
    if owner is None:
        raise HTTPException(503, 'Could not bind this agent session to a WireUp account.')
    return {'session_id': payload.session_id, 'owner': owner}


@router.get('/tools', dependencies=[Depends(require_local_or_token)])
async def tools(task_mode: str | None = None, scope: str | None = None, full: bool = True):
    """List the MCP tool catalog.

    Defaults to the full registry (so existing clients are unaffected). Pass
    ``task_mode`` (e.g. ``wiring``/``firmware``/``simulation``/``software``/
    ``faults``) or a comma-separated ``scope`` of domain names to narrow the
    catalog to the tools relevant to the active workspace / task mode.
    """
    scope_list = [s.strip() for s in scope.split(',') if s.strip()] if scope else None
    # A caller that names a scope/task_mode gets the narrowed set unless they
    # explicitly ask for the full registry.
    narrow = bool(scope_list or task_mode)
    full_flag = full if not narrow else False
    scoped = scoped_tool_definitions(task_mode=task_mode, scope=scope_list, full=full_flag)
    return {
        'tools': scoped,
        'instructions': INSTRUCTIONS,
        'count': len(scoped),
        'task_mode': task_mode,
        'scope': scope_list,
        'full': full_flag,
    }


@router.get('/status', dependencies=[Depends(require_local_or_token)])
async def status(session_id: str | None = None):
    # Match dispatch()'s (session_id, owner_id) key exactly. Resolving only by
    # session_id used to return the anonymous runtime for a tenant-bound
    # conversation, so status reported a different project than /call touched.
    from backend.wireup.agent.mcp_http import resolve_session_owner
    owner_id = await resolve_session_owner(session_id)
    return await registry.get(session_id, owner_id=owner_id).status()


@router.post('/call', dependencies=[Depends(require_local_or_token)])
async def call(payload: MCPCall):
    # Use the same owner-bound dispatcher as remote Streamable HTTP calls.
    from backend.wireup.agent.mcp_http import dispatch
    return await dispatch(payload.name, payload.arguments, payload.session_id)


@router.post('/reset', dependencies=[Depends(require_local_or_token)])
async def reset(payload: MCPReset):
    await registry.reset(payload.session_id)
    return {'ok': True, 'reset': payload.session_id or 'default'}
