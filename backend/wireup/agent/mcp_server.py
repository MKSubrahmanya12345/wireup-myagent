#!/usr/bin/env python3
"""WireUp MCP server over stdio.

OpenCode launches this process. It advertises the WireUp tool catalog and
forwards every call to the local FastAPI backend, where the real project store,
validator, compiler and browser runtime live. No external model provider is
needed: the OpenCode agent is the reasoning layer.

Environment:
  WIREUP_MCP_BACKEND_URL  Backend origin (default http://127.0.0.1:$BACKEND_PORT)
  WIREUP_MCP_TOKEN        Optional bearer token sent to the backend
  WIREUP_ACCESS_TOKEN     Fallback bearer token (production ingress token)
  WIREUP_MCP_TIMEOUT      Per-call HTTP timeout in seconds (default 600)
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[3]
load_dotenv(ROOT / '.env')

from backend.wireup.agent.mcp_tools import INSTRUCTIONS, TOOL_DEFINITIONS  # noqa: E402
from backend.wireup.agent.tools import scoped_tool_definitions  # noqa: E402

SERVER_NAME = 'wireup'
SERVER_VERSION = '1.0.0'
MAX_TEXT = 150_000


def _base_url() -> str:
    explicit = os.getenv('WIREUP_MCP_BACKEND_URL', '').strip()
    if explicit:
        return explicit.rstrip('/')
    port = os.getenv('BACKEND_PORT') or os.getenv('PORT') or '8000'
    return f'http://127.0.0.1:{port}'


def _token() -> str:
    return os.getenv('WIREUP_MCP_TOKEN', '').strip() or os.getenv('WIREUP_ACCESS_TOKEN', '').strip()


def _timeout() -> float:
    try:
        value = float(os.getenv('WIREUP_MCP_TIMEOUT', '600'))
    except ValueError:
        return 600.0
    return value if value > 0 else 600.0


def _request(method: str, path: str, payload=None):
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode('utf-8')
    headers = {'Accept': 'application/json', 'Content-Type': 'application/json'}
    token = _token()
    if token:
        headers['Authorization'] = f'Bearer {token}'
    request = urllib.request.Request(_base_url() + path, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=_timeout()) as response:
            raw = response.read().decode('utf-8')
    except urllib.error.HTTPError as error:
        detail = error.read().decode('utf-8', 'replace')
        try:
            detail = json.loads(detail).get('detail', detail)
        except ValueError:
            pass
        raise RuntimeError(f'WireUp backend returned HTTP {error.code}: {detail}') from error
    except urllib.error.URLError as error:
        raise RuntimeError(
            f'Cannot reach the WireUp backend at {_base_url()}. Start it with '
            f'`npm run dev:api` (or `npm run dev`) and retry. {error.reason}'
        ) from error
    except TimeoutError as error:
        raise RuntimeError('The WireUp backend did not answer before the MCP timeout.') from error
    try:
        return json.loads(raw)
    except ValueError as error:
        raise RuntimeError('The WireUp backend returned invalid JSON.') from error


def call_backend(name: str, arguments: dict, session_id: str | None = None) -> dict:
    return _request('POST', '/api/mcp/call', {
        'name': name,
        'arguments': arguments,
        'session_id': session_id,
    })


def _text(value) -> str:
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
        except (TypeError, ValueError):
            text = str(value)
    if len(text) > MAX_TEXT:
        return text[:MAX_TEXT] + '\n… [truncated by WireUp MCP]'
    return text


def _tool_result(payload: dict) -> dict:
    if payload.get('ok'):
        result = payload.get('result')
        response = {'content': [{'type': 'text', 'text': _text(result)}], 'isError': False}
        if isinstance(result, dict):
            response['structuredContent'] = result
        return response
    error = payload.get('error') or payload.get('result') or payload
    return {'content': [{'type': 'text', 'text': _text(error)}], 'isError': True}


def _error(message_id, code: int, message: str) -> dict:
    return {'jsonrpc': '2.0', 'id': message_id, 'error': {'code': code, 'message': message}}


def _result(message_id, result) -> dict:
    return {'jsonrpc': '2.0', 'id': message_id, 'result': result}


async def handle_message_async(message, call=call_backend):
    """Handle one JSON-RPC message, awaiting the tool call if it is a coroutine.

    The stdio bridge and the HTTP transport share this one implementation so both
    expose identical tools, schemas, errors and session semantics. ``call`` may be
    sync (stdio's urllib POST) or async (the in-process backend route).
    """
    if not isinstance(message, dict):
        return _error(None, -32600, 'Invalid JSON-RPC message.')
    method = message.get('method')
    message_id = message.get('id')
    is_notification = 'id' not in message

    if method == 'initialize':
        params = message.get('params') or {}
        requested = params.get('protocolVersion')
        protocol = requested if isinstance(requested, str) and requested else '2024-11-05'
        return _result(message_id, {
            'protocolVersion': protocol,
            'capabilities': {'tools': {'listChanged': False}},
            'serverInfo': {'name': SERVER_NAME, 'version': SERVER_VERSION},
            'instructions': INSTRUCTIONS,
        })
    if method in ('notifications/initialized', 'notifications/cancelled', 'notifications/roots/list_changed'):
        return None
    if method == 'ping':
        return _result(message_id, {})
    if method == 'tools/list':
        params = message.get('params') or {}
        # Default to the full catalog so existing clients and tests are
        # unaffected. A caller narrows discovery by passing task_mode/scope, or
        # by explicitly setting full=False.
        task_mode = params.get('task_mode')
        scope = params.get('scope')
        explicit_full = params.get('full')
        if explicit_full is False:
            full = False
        elif task_mode is not None or scope is not None:
            full = False
        else:
            full = True
        tools = scoped_tool_definitions(task_mode=task_mode, scope=scope, full=full)
        return _result(message_id, {'tools': tools, 'full': bool(full)})
    if method == 'tools/call':
        params = message.get('params') or {}
        name = params.get('name')
        arguments = params.get('arguments') or {}
        if not isinstance(name, str) or not name:
            return _error(message_id, -32602, 'tools/call requires a tool name.')
        if not isinstance(arguments, dict):
            return _error(message_id, -32602, 'tools/call arguments must be a JSON object.')
        meta = params.get('_meta') or {}
        session_id = None
        if isinstance(meta, dict):
            # OpenCode has used its namespaced key in remote MCP calls; accept the
            # standard sessionID form as well so a client/version change cannot
            # silently drop the tenant binding.
            for key in ('ai.opencode/sessionID', 'sessionID', 'session_id'):
                value = meta.get(key)
                if isinstance(value, str) and value.strip():
                    session_id = value.strip()
                    break
        try:
            payload = call(name, arguments, session_id)
            if inspect.isawaitable(payload):
                payload = await payload
        except Exception as error:  # transport failures are agent-visible tool errors
            return _result(message_id, {
                'content': [{'type': 'text', 'text': str(error)}],
                'isError': True,
            })
        return _result(message_id, _tool_result(payload))
    if method in ('resources/list', 'resources/templates/list', 'prompts/list'):
        key = {'resources/list': 'resources', 'resources/templates/list': 'resourceTemplates',
               'prompts/list': 'prompts'}[method]
        return _result(message_id, {key: []})
    if method == 'logging/setLevel':
        return _result(message_id, {})
    if is_notification:
        return None
    return _error(message_id, -32601, f'Unsupported method: {method}')


def handle_message(message, call=call_backend):
    """Synchronous wrapper used by the stdio loop (and by tests)."""
    return asyncio.run(handle_message_async(message, call))


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            response = _error(None, -32700, 'Parse error: expected one JSON object per line.')
        else:
            try:
                response = handle_message(message)
            except Exception as error:  # never crash the transport
                print(f'wireup-mcp: {error}', file=sys.stderr, flush=True)
                response = _error(message.get('id') if isinstance(message, dict) else None,
                                  -32603, f'Internal error: {error}')
        if response is None:
            continue
        try:
            sys.stdout.write(json.dumps(response, ensure_ascii=False, default=str) + '\n')
            sys.stdout.flush()
        except BrokenPipeError:
            return


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
