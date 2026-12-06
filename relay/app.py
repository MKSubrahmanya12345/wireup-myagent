"""The relay's HTTP surface: OpenAI-compatible chat, state, and the gateway.

One public port serves three things:

1. The relay itself — ``/v1/chat/completions`` (streaming and not) with
   failover across the free-model rotation, ``/v1/models``, ``/health`` and
   ``/state``.
2. A transparent gateway to the OpenCode server running inside the same box
   (``GATEWAY_UPSTREAM``), so clients hit one origin. Relay-owned paths never
   leak upstream; an unknown path under them stays a relay 404.
3. A password-protected operator surface: a PTY terminal into the box and an
   MCP connectivity check.

Design notes that matter to real clients:

* Streaming responses pass the upstream bytes through untouched (the SSE
  framing is the upstream's own), and failover happens *before the first
  byte*, bounded by ``RELAY_FIRST_BYTE_TIMEOUT``.
* OpenCode's free-tier limit is a policy block: the relay answers it locally
  for a short window (``RELAY_POLICY_FASTFAIL_SECONDS``) so client retries do
  not re-pay the same refusal upstream.
* The gateway waits for a booting OpenCode (``GATEWAY_READY_TIMEOUT``) but
  fails fast once the box has answered at least once, and for HEAD probes.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import pty
import secrets
import select
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from relay.catalog import load_catalog
from relay.failover import RelayEngine, is_policy_error

SERVICE_NAME = 'wireup-free-model-relay'
DEFAULT_FIRST_BYTE_TIMEOUT = 35.0
DEFAULT_READY_TIMEOUT = 25.0
DEFAULT_POLICY_FASTFAIL_SECONDS = 120.0
UPSTREAM_REQUEST_TIMEOUT = 35.0

RELAY_OWNED_PREFIXES = ('v1/', 'state', 'operator', 'health')
HOP_BY_HOP = frozenset({
    'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
    'te', 'trailer', 'transfer-encoding', 'upgrade',
})


def build_engine(environ: dict[str, str] | None = None,
                 state_path: str | Path | None = None) -> RelayEngine:
    """Build the relay engine from environment settings.

    ``RELAY_STATE_PATH`` names the persistence file; ``-`` (or
    ``RELAY_PERSIST_STATE=0``) opts out entirely, which is what tests and
    ephemeral deploys want.
    """
    env = dict(environ or {})
    if state_path is None:
        raw = (env.get('RELAY_STATE_PATH') or '').strip()
        persist_off = raw == '-' or env.get('RELAY_PERSIST_STATE', '').strip() == '0'
        if persist_off:
            state_path = None
        elif raw:
            state_path = Path(raw)
        else:
            state_path = Path('/tmp/wireup-relay-state.json')
    return RelayEngine(load_catalog(env), environ=env, state_path=state_path)


def _strip_hop_by_hop(headers: httpx.Headers) -> list[tuple[str, str]]:
    return [(key, value) for key, value in headers.multi_items()
            if key.lower() not in HOP_BY_HOP and key.lower() != 'content-length']


def _raw_header_items(request: Request) -> list[tuple[str, str]]:
    """Starlette headers as decoded (key, value) pairs, duplicates included."""
    return [(key.decode('latin-1'), value.decode('latin-1')) for key, value in request.headers.raw]


def create_app(engine: RelayEngine | None = None, transport: httpx.BaseTransport | None = None,
               environ: dict[str, str] | None = None) -> FastAPI:
    """Assemble the relay app.

    ``environ`` is the deployment's setting source (it wins over os.environ);
    ``transport`` is an httpx transport used for *all* outbound calls, which is
    how tests inject a fake upstream.
    """
    provided = dict(environ or {})
    settings = {**os.environ, **provided}
    engine = engine or build_engine(environ=settings)
    mode = (provided.get('RELAY_MODE') or settings.get('RELAY_MODE') or 'relay').strip() or 'relay'

    def cfg(name: str, default: str = '') -> str:
        # Provided environ wins; os.environ is read live so operators can
        # change gateway settings without rebuilding the app.
        if name in provided:
            return provided.get(name, default)
        return os.environ.get(name, default)

    app = FastAPI(title=SERVICE_NAME, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.relay_engine = engine
    app.state.transport = transport
    client = httpx.AsyncClient(transport=transport, timeout=UPSTREAM_REQUEST_TIMEOUT)
    app.state.upstream_client = client
    app.state.policy_guard: dict[str, Any] = {'until': 0.0, 'model': None, 'upstream': ''}
    app.state.gateway_connected = False
    app.state.terminals: dict[str, dict[str, Any]] = {}
    app.router.on_shutdown.append(client.aclose)

    def _authorized(request: Request, token: str) -> bool:
        return bool(token) and request.headers.get('authorization') == f'Bearer {token}'

    def _unauthorized() -> JSONResponse:
        return JSONResponse({'error': {'type': 'auth_required',
                                       'message': 'A valid bearer token is required.'}},
                            status_code=401)

    def _guard_active() -> bool:
        return app.state.policy_guard['until'] > time.monotonic()

    def _policy_payload(model_id: str | None, upstream_text: str, attempts: list[dict]) -> JSONResponse:
        return JSONResponse({
            'error': {
                'type': 'free_usage_limit',
                'model': model_id,
                'attempts': attempts,
                'message': (
                    'Free-tier usage limit reached on the OpenCode free models. '
                    'Subscribe to OpenCode Go or set RELAY_MODE=direct to use your own '
                    'account directly; free models are an account-level allowance for '
                    'the OpenCode client, so the relay stopped instead of retrying.'
                ),
                'upstream': upstream_text[:500],
            },
        }, status_code=429, headers={'retry-after': '3600'})

    def _policy_error_response(model_id: str | None, upstream_text: str,
                               attempts: list[dict]) -> JSONResponse:
        seconds = float(cfg('RELAY_POLICY_FASTFAIL_SECONDS',
                            str(DEFAULT_POLICY_FASTFAIL_SECONDS)) or 0)
        if seconds > 0:
            app.state.policy_guard.update({
                'until': time.monotonic() + seconds,
                'model': model_id,
                'upstream': upstream_text[:500],
            })
        return _policy_payload(model_id, upstream_text, attempts)

    # --- banner ------------------------------------------------------------
    @app.get('/', response_model=None)
    async def banner() -> JSONResponse:
        return JSONResponse({
            'service': SERVICE_NAME,
            'endpoint': '/v1/chat/completions',
            'models': [model.id for model in engine.models],
            'mode': mode,
        })

    # --- health ------------------------------------------------------------
    async def _probe_opencode(upstream: str) -> dict[str, Any]:
        try:
            probe = await client.get(f'{upstream.rstrip("/")}/global/health')
        except httpx.HTTPError as error:
            return {'configured': True, 'reachable': False, 'error': str(error)[:300]}
        return {'configured': True, 'reachable': True, 'status': probe.status_code}

    @app.api_route('/health', methods=['GET'], response_model=None)
    async def health() -> JSONResponse:
        snapshot = engine.snapshot()
        body: dict[str, Any] = {
            'ok': True,
            'configured': len(engine.usable()),
            'available': len(snapshot['available']),
            'mode': mode,
            'policy_blocked': snapshot['policy_blocked'],
            'policy_fastfail': _guard_active(),
            'gateway': cfg('GATEWAY_UPSTREAM') or None,
        }
        upstream = cfg('GATEWAY_UPSTREAM')
        if upstream:
            body['opencode'] = await _probe_opencode(upstream)
        return JSONResponse(body)

    @app.api_route('/health', methods=['HEAD'], response_model=None)
    async def health_head() -> Response:
        # Render's health check: cheap, never probes upstream.
        return Response(status_code=200)

    # --- model listing -----------------------------------------------------
    @app.get('/v1/models', response_model=None)
    async def models() -> JSONResponse:
        data = [{'id': 'auto', 'object': 'model', 'free': True, 'owned_by': SERVICE_NAME}]
        data.extend({'id': model.id, 'object': 'model', 'free': True,
                     'context': model.context, 'owned_by': model.provider}
                    for model in engine.models)
        return JSONResponse({'object': 'list', 'data': data})

    # --- state -------------------------------------------------------------
    @app.get('/state', response_model=None)
    async def state(request: Request) -> Response | JSONResponse:
        token = cfg('RELAY_TOKEN')
        if token and not _authorized(request, token):
            return _unauthorized()
        snapshot = engine.snapshot()
        snapshot['mode'] = mode
        return JSONResponse(snapshot)

    @app.post('/state/reset', response_model=None)
    async def state_reset(request: Request) -> Response | JSONResponse:
        token = cfg('RELAY_TOKEN')
        if token and not _authorized(request, token):
            return _unauthorized()
        cleared = engine.reset()
        app.state.policy_guard.update({'until': 0.0, 'model': None, 'upstream': ''})
        return JSONResponse({'ok': True, 'cleared': cleared})

    # --- the relay itself --------------------------------------------------
    def _upstream_headers(slot, stream: bool) -> dict[str, str]:
        key = (engine.environ.get(slot.model.api_key_env) or '').strip()
        headers = {'authorization': f'Bearer {key}', 'content-type': 'application/json'}
        if stream:
            headers['accept'] = 'text/event-stream'
        return headers

    def _exhausted(attempts: list[dict[str, Any]]) -> JSONResponse:
        described = '; '.join(
            f'{item["model"]} rate-limited' if item.get('status') == 429
            else f'{item["model"]} transport error' if item.get('status') is None
            else f'{item["model"]} HTTP {item.get("status")}'
            for item in attempts)
        return JSONResponse({
            'error': {
                'type': 'relay_exhausted',
                'attempts': attempts,
                'message': f'All free models failed: {described}.',
            },
        }, status_code=503, headers={'retry-after': '30'})

    @app.post('/v1/chat/completions', response_model=None)
    async def chat(request: Request) -> Response:
        token = cfg('RELAY_TOKEN')
        if token and not _authorized(request, token):
            return _unauthorized()
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({'error': {'type': 'invalid_request',
                                           'message': 'Request body must be JSON.'}},
                                status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({'error': {'type': 'invalid_request',
                                           'message': 'Request body must be a JSON object.'}},
                                status_code=400)
        requested = body.get('model') if isinstance(body.get('model'), str) and body.get('model') else 'auto'
        stream = bool(body.get('stream'))
        first_byte_timeout = 0.0
        raw_timeout = cfg('RELAY_FIRST_BYTE_TIMEOUT')
        if raw_timeout:
            try:
                first_byte_timeout = float(raw_timeout)
            except ValueError:
                first_byte_timeout = 0.0

        plan = engine.plan(requested)
        if not plan.slots and not engine.usable():
            missing = sorted({model.api_key_env for model in engine.models
                              if not model.configured(engine.environ)})
            return JSONResponse({
                'error': {
                    'type': 'relay_unconfigured',
                    'message': ('No upstream credentials configured. Set '
                                + ', '.join(missing or ['OPENCODE_API_KEY'])
                                + '. Get a free key at https://opencode.ai/zen.'),
                },
            }, status_code=503)
        if _guard_active():
            guard = app.state.policy_guard
            response = _policy_payload(guard['model'], guard['upstream'], [])
            response.headers['x-wireup-relay-fastfail'] = '1'
            return response

        attempts: list[dict[str, Any]] = []
        for slot in plan.slots:
            url = slot.model.base_url.rstrip('/') + '/chat/completions'
            payload = {**body, 'model': slot.model.model, 'stream': stream}
            try:
                upstream_request = client.build_request(
                    'POST', url, json=payload, headers=_upstream_headers(slot, stream))
                # The first-byte budget covers connection + headers + (for live
                # streams) the wait for the first body chunk below. A transport
                # that already buffered the whole answer (e.g. an in-process
                # mock) counts as having delivered its first byte.
                if first_byte_timeout > 0:
                    upstream = await asyncio.wait_for(
                        client.send(upstream_request, stream=True), timeout=first_byte_timeout)
                else:
                    upstream = await client.send(upstream_request, stream=True)
            except (TimeoutError, asyncio.TimeoutError) as error:
                detail = 'transport error: no first byte within RELAY_FIRST_BYTE_TIMEOUT'
                attempts.append({'model': slot.id, 'status': None, 'error': detail})
                engine.note_failure(slot, None, detail)
                continue
            except httpx.HTTPError as error:
                detail = f'transport error: {error}'
                attempts.append({'model': slot.id, 'status': None, 'error': detail})
                engine.note_failure(slot, None, detail)
                continue
            if upstream.status_code != 200:
                text = (await upstream.aread()).decode('utf-8', 'replace')
                await upstream.aclose()
                if is_policy_error(text):
                    attempts.append({'model': slot.id, 'status': upstream.status_code})
                    engine.note_failure(slot, upstream.status_code, text, policy=True)
                    return _policy_error_response(slot.id, text, attempts)
                engine.note_failure(slot, upstream.status_code, text,
                                    retry_after=upstream.headers.get('retry-after'))
                attempts.append({'model': slot.id, 'status': upstream.status_code})
                continue
            if stream:
                # A live stream yields its raw bytes untouched; a transport
                # that already buffered the body (mock transports, small
                # upstreams) replays the buffered bytes once.
                buffered = upstream.content if upstream.is_stream_consumed else None
                raw = None if buffered is not None else upstream.aiter_raw()
                first = None
                if raw is not None and first_byte_timeout > 0:
                    try:
                        first = await asyncio.wait_for(anext(raw), timeout=first_byte_timeout)
                    except (TimeoutError, asyncio.TimeoutError) as error:
                        await upstream.aclose()
                        detail = 'transport error: no first byte within RELAY_FIRST_BYTE_TIMEOUT'
                        attempts.append({'model': slot.id, 'status': None, 'error': detail})
                        engine.note_failure(slot, None, detail)
                        continue
                    except httpx.HTTPError as error:
                        await upstream.aclose()
                        detail = f'transport error: {error}'
                        attempts.append({'model': slot.id, 'status': None, 'error': detail})
                        engine.note_failure(slot, None, detail)
                        continue

                async def passthrough(first_chunk: bytes | None = None,
                                      iterator=None, buffered_body: bytes | None = None):
                    if first_chunk is not None:
                        yield first_chunk
                    if buffered_body is not None:
                        yield buffered_body
                    elif iterator is not None:
                        async for chunk in iterator:
                            yield chunk
                    await upstream.aclose()

                engine.note_success(slot)
                if attempts:
                    engine.note_failover()
                headers = {
                    'x-wireup-relay-model': slot.id,
                    'x-wireup-relay-attempts': str(len(attempts) + 1),
                    'cache-control': 'no-store',
                }
                return StreamingResponse(
                    passthrough(first, raw, buffered),
                    status_code=200,
                    media_type=upstream.headers.get('content-type', 'text/event-stream'),
                    headers=dict(headers),
                )
            data = upstream.json()
            await upstream.aclose()
            engine.note_success(slot)
            if attempts:
                engine.note_failover()
            data['model'] = requested  # the client keeps the id it asked for
            data['relay'] = {'served_by': slot.id, 'attempts': attempts}
            return JSONResponse(data, headers={
                'x-wireup-relay-model': slot.id,
                'x-wireup-relay-attempts': str(len(attempts) + 1),
            })
        return _exhausted(attempts)

    # --- operator surface --------------------------------------------------
    def _operator_authorized(request: Request) -> bool:
        password = cfg('OPENCODE_SERVER_PASSWORD')
        return bool(password) and request.headers.get('authorization') == f'Bearer {password}'

    @app.post('/operator/terminal', response_model=None)
    async def operator_terminal(request: Request) -> Response | JSONResponse:
        if not _operator_authorized(request):
            return _unauthorized()
        master, slave = pty.openpty()
        os.set_blocking(master, False)
        process = subprocess.Popen(
            ['/bin/bash', '-i'],
            stdin=slave, stdout=slave, stderr=slave,
            start_new_session=True, close_fds=True,
        )
        os.close(slave)
        key = secrets.token_urlsafe(16)
        app.state.terminals[key] = {'fd': master, 'process': process, 'buffer': b''}
        return JSONResponse({'session': key})

    def _terminal(key: str) -> dict[str, Any] | None:
        return app.state.terminals.get(key)

    @app.post('/operator/terminal/{key}/input', response_model=None)
    async def operator_input(key: str, request: Request) -> Response | JSONResponse:
        if not _operator_authorized(request):
            return _unauthorized()
        session = _terminal(key)
        if session is None:
            return JSONResponse({'error': {'type': 'not_found',
                                           'message': 'No such terminal session.'}},
                                status_code=404)
        try:
            body = await request.json()
            data = base64.b64decode(body.get('data') or '')
            os.write(session['fd'], data)
        except (ValueError, OSError) as error:
            return JSONResponse({'error': {'type': 'terminal_error',
                                           'message': str(error)[:300]}}, status_code=400)
        return JSONResponse({'ok': True})

    @app.get('/operator/terminal/{key}/output', response_model=None)
    async def operator_output(key: str, request: Request) -> Response | JSONResponse:
        if not _operator_authorized(request):
            return _unauthorized()
        session = _terminal(key)
        if session is None:
            return JSONResponse({'error': {'type': 'not_found',
                                           'message': 'No such terminal session.'}},
                                status_code=404)
        fresh = b''
        while True:
            readable, _, _ = select.select([session['fd']], [], [], 0)
            if not readable:
                break
            try:
                chunk = os.read(session['fd'], 65536)
            except OSError:
                break
            if not chunk:
                break
            fresh += chunk
        session['buffer'] = (session['buffer'] + fresh)[-100_000:]
        return JSONResponse({'data': base64.b64encode(fresh).decode('ascii')})

    @app.delete('/operator/terminal/{key}', response_model=None)
    async def operator_close(key: str, request: Request) -> Response | JSONResponse:
        if not _operator_authorized(request):
            return _unauthorized()
        session = _terminal(key)
        if session is None:
            return JSONResponse({'error': {'type': 'not_found',
                                           'message': 'No such terminal session.'}},
                                status_code=404)
        try:
            session['process'].terminate()
        except OSError:
            pass
        try:
            os.close(session['fd'])
        except OSError:
            pass
        app.state.terminals.pop(key, None)
        return JSONResponse({'ok': True})

    @app.get('/operator/mcp-check', response_model=None)
    async def operator_mcp_check(request: Request) -> Response | JSONResponse:
        if not _operator_authorized(request):
            return _unauthorized()
        url = cfg('WIREUP_MCP_URL')
        token = cfg('WIREUP_MCP_TOKEN')
        if not url:
            return JSONResponse({'connected': False,
                                 'error': 'WIREUP_MCP_URL is not configured.'})
        headers = {'authorization': f'Bearer {token}'} if token else {}
        try:
            probe = await client.post(url, headers=headers,
                                      json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list',
                                            'params': {}})
            body = probe.json()
        except (httpx.HTTPError, ValueError) as error:
            return JSONResponse({'connected': False, 'error': str(error)[:300]})
        if not isinstance(body, dict) or not isinstance(body.get('result'), dict):
            return JSONResponse({'connected': False, 'error': 'The MCP endpoint did not answer tools/list.'})
        tools = body['result'].get('tools')
        return JSONResponse({'connected': True,
                             'tool_count': len(tools) if isinstance(tools, list) else 0,
                             'tools': [item.get('name') for item in tools[:64]]
                             if isinstance(tools, list) else []})

    # --- gateway proxy -----------------------------------------------------
    @app.get('/favicon.ico', response_model=None)
    async def favicon() -> Response:
        return Response(status_code=204)

    @app.api_route('/{path:path}', methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'], response_model=None)
    async def gateway(path: str, request: Request) -> Response:
        if path.startswith(RELAY_OWNED_PREFIXES) or path in ('health', 'state', 'state/reset'):
            return JSONResponse({'error': {'type': 'not_found',
                                           'message': 'Unknown relay endpoint.'}},
                                status_code=404)
        upstream = cfg('GATEWAY_UPSTREAM')
        if not upstream:
            return JSONResponse({'error': {
                'type': 'not_found',
                'message': (f'{path} is not a relay endpoint and no GATEWAY_UPSTREAM '
                            'is configured, so there is nothing to proxy to.'),
            }}, status_code=404)
        target = upstream.rstrip('/') + '/' + path
        if request.url.query:
            target += '?' + request.url.query
        forward = [(key, value) for key, value in _raw_header_items(request)
                   if key.lower() not in HOP_BY_HOP
                   and key.lower() not in ('host', 'content-length', 'accept-encoding')]
        forward.append(('accept-encoding', 'identity'))
        body = await request.body()
        ready_timeout = DEFAULT_READY_TIMEOUT
        raw_ready = cfg('GATEWAY_READY_TIMEOUT')
        if raw_ready:
            try:
                ready_timeout = float(raw_ready)
            except ValueError:
                ready_timeout = DEFAULT_READY_TIMEOUT
        deadline = time.monotonic() + ready_timeout
        fail_fast = request.method == 'HEAD' or app.state.gateway_connected
        while True:
            try:
                upstream_request = client.build_request(
                    request.method, target, headers=forward, content=body or None)
                upstream = await client.send(upstream_request, stream=True)
                break
            except httpx.HTTPError as error:
                if fail_fast or time.monotonic() >= deadline:
                    return JSONResponse({'error': {
                        'type': 'upstream_unreachable',
                        'message': (f'OpenCode at {upstream} is not answering ({str(error)[:200]}). '
                                    'Check that `opencode serve` is running inside the box and that '
                                    f'OPENCODE_API_KEY is set; waited up to {ready_timeout:g}s.'),
                    }}, status_code=502)
                await asyncio.sleep(min(0.25, max(0.01, deadline - time.monotonic())))
        app.state.gateway_connected = True
        headers = _strip_hop_by_hop(upstream.headers)
        media_type = upstream.headers.get('content-type')

        async def proxy_stream():
            try:
                if upstream.is_stream_consumed:
                    # The transport already buffered the body; replay it once.
                    body = upstream.content
                    if body:
                        yield body
                else:
                    async for chunk in upstream.aiter_raw():
                        yield chunk
            finally:
                await upstream.aclose()

        return StreamingResponse(proxy_stream(), status_code=upstream.status_code,
                                 headers=dict(headers), media_type=media_type)

    return app
