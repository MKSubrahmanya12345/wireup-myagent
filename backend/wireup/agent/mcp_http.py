"""WireUp MCP over HTTP, for an agent that is not on this machine.

The stdio bridge (``backend/mcp_server.py``) only works when OpenCode runs
*inside* the repository, because it launches a local process. The agent box runs
on its own host, so it needs a URL instead:

    {"type": "remote", "url": "https://<backend>/api/mcp/http",
     "headers": {"Authorization": "Bearer $WIREUP_MCP_TOKEN"}}

This module serves the same JSON-RPC surface over Streamable HTTP. It reuses
``handle_message_async`` so a remote agent sees exactly the same 31 tools,
schemas, instructions and error text as a local one — no second, weaker catalog.

Transport details that matter to real clients:

* ``POST /api/mcp/http`` accepts one JSON-RPC object or a batch array and answers
  with ``application/json``. Notifications-only bodies get ``202 Accepted``.
* Within a batch, independent read-only tools run concurrently under a bounded
  semaphore (``WIREUP_MCP_MAX_PARALLEL_TOOLS``, default 8). Mutations, compile
  and runtime-control calls stay sequential and in request order; replies are
  always returned in request order.
* The server is stateless for transport purposes but issues an ``Mcp-Session-Id``
  on ``initialize``; clients echo it back and it becomes the tool-runtime key, so
  two agent boxes never share a "selected project".
* ``GET`` answers ``405 Method Not Allowed`` with ``Allow: POST`` because this
  server never pushes server-initiated SSE messages; ``DELETE`` accepts a session
  teardown. Both are what the Streamable HTTP spec asks of a stateless server.

Auth is the existing MCP guard: loopback, or ``Authorization: Bearer`` matching
``WIREUP_MCP_TOKEN`` (falling back to ``WIREUP_ACCESS_TOKEN``).
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

import backend.wireup.agent.agent_latency as agent_latency
from backend.wireup.core.logging_config import get_logger
from backend.wireup.agent.mcp_routes import registry, require_local_or_token
from backend.wireup.agent.mcp_server import handle_message_async
from backend.wireup.agent.mcp_tools import error_payload, success_payload
from backend.wireup.agent.state_handles import extract_handles

logger = get_logger('wireup.mcp_http')

router = APIRouter(prefix='/api/mcp', tags=['mcp'])

PROTOCOL_FALLBACK = '2025-06-18'
SESSION_HEADER = 'mcp-session-id'

DEFAULT_MAX_PARALLEL_TOOLS = 8

# Explicit allow-list for JSON-RPC batch concurrency. Only tools with no
# project, compiler or runtime side effects may overlap. Consumptive reads
# (read_serial), runtime control (send_serial, run_simulation, ...), verify/
# testbench calls, software run/publish commands and every mutation stay
# sequential so one subagent cannot race another's project state.
READ_ONLY_TOOLS = frozenset({
    'status', 'list_projects',
    'read_project', 'search_components', 'search_example_requirements',
    'get_example_reference', 'search_libraries', 'list_libraries',
    'validate_circuit', 'analyze_preflight', 'generate_bom',
    'read_firmware', 'read_compiler_errors', 'read_simulation_results',
    'read_instruments', 'list_software_files', 'read_software_file',
    'read_software_diagnostics', 'analyze_software_contract', 'calculator',
    'get_task_status', 'inspect_signal_anomalies', 'summarize_bus_traffic',
    'diff_simulation_runs',
})


def max_parallel_tools() -> int:
    """Bounded fan-out for read-only tools in one MCP batch."""
    raw = (os.getenv('WIREUP_MCP_MAX_PARALLEL_TOOLS') or '').strip()
    if not raw:
        return DEFAULT_MAX_PARALLEL_TOOLS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_PARALLEL_TOOLS
    return value if value > 0 else DEFAULT_MAX_PARALLEL_TOOLS


def is_parallel_read(message: Any) -> bool:
    """True only for tools/call messages whose tool is on the read-only list."""
    if not isinstance(message, dict) or message.get('method') != 'tools/call':
        return False
    params = message.get('params')
    if not isinstance(params, dict):
        return False
    name = params.get('name')
    return isinstance(name, str) and name in READ_ONLY_TOOLS

# A remote agent box calls this endpoint once *per tool call*. Each call used to
# resolve the tenant with two database queries (thread owner, then is_active),
# which on a hosted Postgres adds a round trip to every sequential tool step.
# The mapping is stable for the life of a session, so cache it briefly. The TTL
# is deliberately short and all negative results are re-checked, so revoking a
# user can never leave a session bound for more than a few seconds; the admin
# update and thread-deletion paths invalidate eagerly anyway.
DEFAULT_OWNER_CACHE_SECONDS = 20.0
MAX_CACHED_OWNERS = 256
_owner_cache: dict[str, tuple[str, float]] = {}
_owner_cache_lock = threading.Lock()


def owner_cache_ttl() -> float:
    """Seconds a resolved session -> owner mapping may be reused (0 disables)."""
    raw = (os.getenv('WIREUP_MCP_OWNER_CACHE_SECONDS') or '').strip()
    if not raw:
        return DEFAULT_OWNER_CACHE_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_OWNER_CACHE_SECONDS
    return min(max(value, 0.0), 300.0)


def _cached_owner(session_id: str) -> str | None:
    ttl = owner_cache_ttl()
    if ttl <= 0:
        return None
    with _owner_cache_lock:
        entry = _owner_cache.get(session_id)
        if entry and time.monotonic() < entry[1]:
            return entry[0]
        _owner_cache.pop(session_id, None)
    return None


def _remember_owner(session_id: str, owner_id: str) -> None:
    ttl = owner_cache_ttl()
    if ttl <= 0:
        return
    with _owner_cache_lock:
        if len(_owner_cache) >= MAX_CACHED_OWNERS:
            _owner_cache.pop(next(iter(_owner_cache)))
        _owner_cache[session_id] = (owner_id, time.monotonic() + ttl)


def invalidate_owner_cache(session_id: str | None = None) -> None:
    """Drop one session, or every mapping (user deactivated / deleted)."""
    with _owner_cache_lock:
        if session_id is None:
            _owner_cache.clear()
        else:
            _owner_cache.pop(session_id, None)


def clear_owner_cache() -> None:
    """Alias used by tests and by the admin account-update path."""
    invalidate_owner_cache(None)


def _session_from(request: Request) -> str:
    return (request.headers.get(SESSION_HEADER) or '').strip()


async def resolve_session_owner(session_id: str | None) -> str | None:
    """Resolve the tenant key that every dispatch/status lookup must share."""
    if not session_id:
        return None
    owner_id = _cached_owner(session_id)
    if owner_id is None:
        from backend.wireup.agent.agent_threads import owner_id_for_agent_session
        owner_id = await owner_id_for_agent_session(session_id)
        # Only positive resolutions are cached: an unknown/unbound
        # session must be re-checked on the very next call.
        if owner_id:
            _remember_owner(session_id, owner_id)
    return owner_id


async def dispatch(name: str, arguments: dict, session_id: str | None = None) -> dict[str, Any]:
    """Run a tool call in a runtime bound to its saved conversation's owner.

    The whole dispatch (tenant lookup + project load + tool + persistence) is
    timed: on a split deployment this is exactly the cost of one agent-box ->
    backend HTTPS round trip. Read-only batch members pay it concurrently;
    mutations, compile and runtime-control calls pay it in request order.
    """
    started = time.monotonic()
    ok = True
    try:
        owner_id = await resolve_session_owner(session_id)
        runtime = registry.get(session_id, owner_id=owner_id)
        # The transport is stateless: a session_id is only a routing key. Any
        # substantive state (project, simulation run, draft circuit, testbench)
        # is resolved from the caller-supplied handles below against the
        # persistent store, so a different replica can serve the next poll.
        handles = extract_handles(arguments)
        try:
            result = await runtime.dispatch(
                name, arguments,
                project_id=handles.get('project_id'),
                thread_id=handles.get('thread_id'),
                sim_id=handles.get('sim_id'),
            )
        except Exception as error:  # tool failures are data for the agent
            ok = False
            return error_payload(error)
        return success_payload(result)
    finally:
        duration_ms = (time.monotonic() - started) * 1000.0
        agent_latency.record_tool(name, duration_ms, ok, session_id=session_id)
        logger.info('MCP tool %s: %.1fms (session=%s, ok=%s)',
                    name, duration_ms, session_id or 'default', ok)


async def _handle(body: Any, request: Request, session_id: str) -> Response:
    async def call(name: str, arguments: dict, meta_session: str | None = None):
        return await dispatch(name, arguments, meta_session or session_id or None)

    headers = {'cache-control': 'no-store'}
    if isinstance(body, list):
        if not body:
            return JSONResponse(
                {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32600, 'message': 'Empty JSON-RPC batch.'}},
                status_code=400, headers=headers,
            )
        semaphore = asyncio.Semaphore(max_parallel_tools())

        async def run_parallel(item):
            async with semaphore:
                return await handle_message_async(item, call)

        responses = []
        index = 0
        while index < len(body):
            if is_parallel_read(body[index]):
                # Gather consecutive read-only calls only. A mutation, compile
                # or runtime-control call is a barrier: everything before it
                # finishes first, and nothing after it starts until it returns.
                group = []
                while index < len(body) and is_parallel_read(body[index]):
                    group.append(body[index])
                    index += 1
                # gather() keeps the input order even when calls finish out of
                # order, so the JSON-RPC reply array still mirrors the request.
                responses.extend(await asyncio.gather(*(run_parallel(item) for item in group)))
            else:
                responses.append(await handle_message_async(body[index], call))
                index += 1
        responses = [response for response in responses if response is not None]
        if not responses:
            return Response(status_code=202, headers=headers)
        return JSONResponse(responses, headers=headers)

    response = await handle_message_async(body, call)
    if response is None:
        return Response(status_code=202, headers=headers)
    return JSONResponse(response, headers=headers)


@router.post('/http', dependencies=[Depends(require_local_or_token)])
async def mcp_http(request: Request):
    try:
        body = json.loads((await request.body()) or b'null')
    except ValueError:
        return JSONResponse(
            {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': 'Parse error: invalid JSON.'}},
            status_code=400,
            headers={'cache-control': 'no-store'},
        )

    session_id = _session_from(request)
    issued = ''
    is_initialize = (isinstance(body, dict) and body.get('method') == 'initialize') or (
        isinstance(body, list) and any(isinstance(item, dict) and item.get('method') == 'initialize' for item in body)
    )
    if is_initialize and not session_id:
        session_id = f'mcp-{uuid.uuid4().hex[:16]}'
        issued = session_id

    if isinstance(body, dict) and body.get('method') == 'initialize':
        logger.info('MCP remote session initialized (%s)', session_id)
    # tools/call timings are emitted by dispatch(), where the full tool cost is
    # known; logging them here as well would double every MCP line in the logs.

    response = await _handle(body, request, session_id)
    if issued:
        response.headers[SESSION_HEADER] = issued
    return response


@router.get('/http', include_in_schema=False)
async def mcp_http_get():
    # Stateless server: no server-initiated SSE stream to offer.
    return Response(status_code=405, headers={'allow': 'POST, DELETE', 'cache-control': 'no-store'})


@router.delete('/http', include_in_schema=False)
async def mcp_http_delete(request: Request, _: None = Depends(require_local_or_token)):
    await registry.reset(_session_from(request) or None)
    return {'ok': True, 'closed': _session_from(request) or 'default'}
