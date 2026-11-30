"""WireUp → agent box bridge.

The agent box is the third deployable: an OpenCode server (``opencode serve``)
whose model is the free-model relay and whose MCP server is this backend. The
browser must never talk to it directly (the preview iframe has no network, and
the box's password must not reach a browser), so everything goes through here:

    GET  /api/agent/status                     box health + which free model serves
    GET  /api/agent/sessions                   recent sessions on the box
    POST /api/agent/sessions                   create a session
    GET  /api/agent/sessions/{id}/messages     full transcript
    POST /api/agent/sessions/{id}/messages     prompt the agent, stream the reply (SSE)
    POST /api/agent/sessions/{id}/abort        cancel the running turn
    POST /api/agent/models/reset               clear relay lockouts

Saved conversations (Postgres, so they survive a box restart):
    GET    /api/agent/threads                  the user's conversations
    POST   /api/agent/threads                  start one
    DELETE /api/agent/threads/{id}             remove one and its messages
    GET    /api/agent/threads/{id}/messages    stored transcript
    POST   /api/agent/threads/{id}/messages    prompt, stream, save both turns

Environment:
  OPENCODE_BASE_URL        origin of the agent box, e.g. https://wireup-agent.onrender.com
  OPENCODE_SERVER_USERNAME basic-auth user (default "opencode")
  OPENCODE_SERVER_PASSWORD basic-auth password (OPENCODE_SERVER_PASSWORD on the box)
  RELAY_URL                origin of the free-model relay (defaults to OPENCODE_BASE_URL:
                           the agent box serves the relay on its own port)
  RELAY_TOKEN              bearer for the relay's /state endpoints
  AGENT_BOX_TIMEOUT        per-request timeout in seconds for control calls (default 60)
  AGENT_BOX_TURN_TIMEOUT   ceiling for one streamed agent turn (default 900)
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

import backend.wireup.agent.agent_latency as agent_latency
import backend.wireup.agent.agent_threads as agent_threads
import backend.wireup.agent.bedrock_provider as bedrock_provider
import backend.wireup.accounts.usage_pricing as usage_pricing
from backend.wireup.hardware.hardware import local_connection
from backend.wireup.core.logging_config import get_logger
from backend.wireup.core.upstream_errors import is_cloudflare_challenge, upstream_http_error

logger = get_logger('wireup.agent_box')

router = APIRouter(prefix='/api/agent', tags=['agent'])

HEARTBEAT_SECONDS = 15.0
DEFAULT_TIMEOUT = 60.0
DEFAULT_TURN_TIMEOUT = 900.0
MAX_PROMPT_CHARS = 20000

# A free Render box has no disk and restarts on every deploy and after ~15 idle
# minutes, so OpenCode's session store (which lives inside the container) empties
# regularly. A session id from before a restart answers 404 forever; the bridge
# opens a fresh one instead of leaving the chat wedged.
SESSION_GONE = 404
RELAY_TOKEN_HINT = (
    'The relay would not share per-model state. Set RELAY_TOKEN on this backend to the same '
    'value as on the agent box (or leave it unset on both) to see model lockouts.'
)


# --- .env for local dev ---
def _is_local_dev() -> bool:
    """True for Electron dev (no deployment mode set) or explicit WIREUP_DEV=true."""
    return (os.getenv('WIREUP_DEPLOYMENT', '').strip().lower() != 'production' and 
            os.getenv('WIREUP_PROD', '').strip() != '1')


# --- configuration ---------------------------------------------------------
def _base_url() -> str:
    return (os.getenv('OPENCODE_BASE_URL') or '').strip().rstrip('/')


def _relay_url() -> str:
    """Origin of the free-model relay.

    The agent box runs the relay on its own public port (the box proxies every
    non-relay path to OpenCode), so the default is the box origin itself. Set
    RELAY_URL only when the relay is a separate service.
    """

    explicit = (os.getenv('RELAY_URL') or '').strip().rstrip('/')
    if explicit:
        return explicit
    return _base_url()


def _relay_token() -> str:
    return (os.getenv('RELAY_TOKEN') or '').strip()


def _timeout() -> float:
    try:
        value = float(os.getenv('AGENT_BOX_TIMEOUT', str(DEFAULT_TIMEOUT)))
    except ValueError:
        return DEFAULT_TIMEOUT
    return value if value > 0 else DEFAULT_TIMEOUT


def _turn_timeout() -> float:
    try:
        value = float(os.getenv('AGENT_BOX_TURN_TIMEOUT', str(DEFAULT_TURN_TIMEOUT)))
    except ValueError:
        return DEFAULT_TURN_TIMEOUT
    return value if value > 0 else DEFAULT_TURN_TIMEOUT


def _auth() -> tuple[httpx.BasicAuth | None, dict[str, str]]:
    password = (os.getenv('OPENCODE_SERVER_PASSWORD') or '').strip()
    username = (os.getenv('OPENCODE_SERVER_USERNAME') or 'opencode').strip() or 'opencode'
    token = (os.getenv('OPENCODE_SERVER_TOKEN') or '').strip()
    if password:
        return httpx.BasicAuth(username, password), {}
    if token:
        return None, {'authorization': f'Bearer {token}'}
    return None, {}


def configured() -> bool:
    return bool(_base_url())


# --- access control --------------------------------------------------------
def _shared_tokens() -> tuple[str, ...]:
    return tuple(
        value.strip() for value in (
            os.getenv('WIREUP_MCP_TOKEN', ''),
            os.getenv('WIREUP_ACCESS_TOKEN', ''),
        ) if value.strip()
    )


async def require_agent_access(request: Request) -> None:
    """Authenticate a user for browser-facing agent APIs; never trust ingress as identity."""

    from backend.wireup.accounts.hardware_auth import get_current_user_from_token

    # Resolve against the users table as well as validating the JWT, so a
    # deactivated/deleted account cannot keep using a still-unexpired token.
    user = await get_current_user_from_token(request)
    if user is not None:
        return

    # Local development retains the loopback workflow. In production, shared
    # service credentials are not accepted on browser-facing agent routes.
    security = request.scope.get('wireup.security', {})
    if security.get('production'):
        raise HTTPException(401, 'A signed-in user account is required for agent features.',
                            headers={'WWW-Authenticate': 'Bearer'})
    if local_connection(request):
        return
    authorization = request.headers.get('authorization', '')
    for token in _shared_tokens():
        if hmac.compare_digest(authorization, f'Bearer {token}'):
            return
    raise HTTPException(403, 'The agent box bridge requires a signed-in user or a valid access token.')


def _new_client(base_url: str | None = None, **kwargs) -> httpx.AsyncClient:
    """Build a box client. Tests monkeypatch this one seam."""

    auth, headers = _auth()
    headers.setdefault('user-agent', 'WireUp-Agent-Bridge/1.0')
    kwargs.setdefault('timeout', _timeout())
    return httpx.AsyncClient(base_url=base_url or _base_url(), auth=auth, headers=headers,
                             follow_redirects=False, **kwargs)


_DEFAULT_NEW_CLIENT = _new_client
TRANSIENT_WAKE_STATUSES = frozenset({502, 503, 504})


def _wake_timeout() -> float:
    raw = (os.getenv('AGENT_BOX_WAKE_TIMEOUT') or '').strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            return 65.0
    # Wait out Render Free Tier cold starts (~35-55s) in production, while keeping
    # monkeypatched unit tests instant unless they opt into AGENT_BOX_WAKE_TIMEOUT.
    return 65.0 if _new_client is _DEFAULT_NEW_CLIENT else 0.0


# The box is a separate Render service, so each control call is a TLS handshake
# plus a proxy hop across the internet. Building a client per call paid that cost
# several times per status poll; one pooled client per origin pays it once.
_clients: dict[str, tuple[object, httpx.AsyncClient]] = {}


def _client(base_url: str | None = None) -> httpx.AsyncClient:
    origin = base_url or _base_url()
    factory = _new_client
    cached = _clients.get(origin)
    if cached is not None and cached[0] is factory and not cached[1].is_closed:
        return cached[1]
    client = _new_client(base_url=origin)
    _clients[origin] = (factory, client)
    return client


async def _drop_client(base_url: str | None = None) -> None:
    """Evict a pooled client after a Render sleep/redeploy drops its keep-alive socket."""

    origin = base_url or _base_url()
    popped = _clients.pop(origin, None)
    if popped is not None:
        try:
            await popped[1].aclose()
        except Exception:
            pass


async def aclose() -> None:
    """Drop pooled connections (app shutdown, and after a box redeploy)."""

    clients = list(_clients.values())
    _clients.clear()
    for _, client in clients:
        try:
            await client.aclose()
        except Exception:  # pragma: no cover - shutdown must not raise
            pass


def _reject_legacy_direct_sessions() -> None:
    """The raw OpenCode-session endpoints are not tenant-scoped."""
    if os.getenv('WIREUP_DEPLOYMENT', '').strip().lower() == 'production':
        raise HTTPException(410, 'Use the saved /api/agent/threads API; raw shared OpenCode sessions are disabled.')


def _ensure_configured() -> None:
    if not configured():
        raise HTTPException(
            503,
            'No agent box is configured. Set OPENCODE_BASE_URL to the OpenCode server URL '
            '(for example https://wireup-agent.onrender.com) and restart the backend.',
        )


async def _request(method: str, path: str, *, json_body: Any = None, params: dict | None = None) -> Any:
    _ensure_configured()
    window = _wake_timeout()
    deadline = time.monotonic() + window
    delay = 0.8
    last_error: Exception | None = None
    response: httpx.Response | None = None

    while True:
        try:
            response = await _client().request(method, path, json=json_body, params=params)
        except httpx.HTTPError as error:
            last_error = error
            await _drop_client()
            remaining = deadline - time.monotonic()
            if remaining > 0:
                logger.info('agent box %s %s waking/reconnecting (%s); retrying in %.1fs', method, path, error, min(delay, remaining))
                await asyncio.sleep(min(delay, remaining))
                delay = min(delay * 1.6, 3.0)
                continue
            logger.warning('agent box %s %s failed: %s', method, path, error)
            raise HTTPException(502, f'The agent box did not answer ({error}). It may be waking up; retry in a moment.') from error

        if response.status_code in TRANSIENT_WAKE_STATUSES:
            await _drop_client()
            remaining = deadline - time.monotonic()
            if remaining > 0:
                logger.info('agent box %s %s returned HTTP %s while waking; retrying in %.1fs', method, path, response.status_code, min(delay, remaining))
                await asyncio.sleep(min(delay, remaining))
                delay = min(delay * 1.6, 3.0)
                continue

        break

    assert response is not None
    if is_cloudflare_challenge(response.status_code, response.headers, response.content):
        detail = upstream_http_error('Agent box', response.status_code, response.headers, response.content)
        logger.warning('agent box %s %s blocked by edge challenge (HTTP %s)', method, path, response.status_code)
        raise HTTPException(502, detail)
    if response.status_code in (401, 403):
        detail = response.text[:300]
        logger.warning('agent box %s %s -> %s (auth mismatch)', method, path, response.status_code)
        raise HTTPException(
            response.status_code,
            f'The agent box rejected credentials (HTTP {response.status_code}). '
            f'Ensure OPENCODE_SERVER_PASSWORD on wireup-backend matches wireup-agent-box. {detail}'.strip(),
        )
    if response.status_code >= 400:
        detail = (upstream_http_error('Agent box', response.status_code, response.headers, response.content)
                  if response.status_code == 429 else response.text[:400])
        logger.warning('agent box %s %s -> %s %s', method, path, response.status_code, detail)
        raise HTTPException(response.status_code if response.status_code < 500 else 502,
                            f'Agent box returned HTTP {response.status_code}: {detail}')
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        return {'raw': response.text[:2000]}


def _api_data(payload: Any) -> Any:
    """Unwrap the data envelope used by OpenCode 2.x HTTP API responses."""
    return payload.get('data') if isinstance(payload, dict) and 'data' in payload else payload


def _configured_model(payload: Any) -> dict[str, str]:
    """Extract the configured default model from OpenCode 2.x config documents."""
    data = _api_data(payload)
    if isinstance(data, dict):
        # Retain compatibility with older OpenCode's /config/providers response.
        default = data.get('default')
        return default if isinstance(default, dict) else {}
    if not isinstance(data, list):
        return {}
    selected: dict[str, str] = {}
    for entry in data:
        if not isinstance(entry, dict) or entry.get('type') != 'document':
            continue
        info = entry.get('info')
        model = info.get('model') if isinstance(info, dict) else None
        if isinstance(model, dict):
            provider_id, model_id = model.get('providerID'), model.get('model')
            if isinstance(provider_id, str) and isinstance(model_id, str):
                selected[provider_id] = model_id
        elif isinstance(model, str) and '/' in model:
            provider_id, model_id = model.split('/', 1)
            if provider_id and model_id:
                selected[provider_id] = model_id
    return selected


async def _send_opencode_prompt(
    client: httpx.AsyncClient,
    session_id: str,
    body: dict[str, Any],
    *,
    model: dict[str, str] | None = None,
) -> httpx.Response:
    """Admit a prompt through OpenCode 2.x and optionally switch its model first."""
    selected_model = model or body.get('model')
    if selected_model:
        selected = await client.post(
            f'/api/session/{session_id}/model',
            json={'model': selected_model},
        )
        if selected.status_code >= 400:
            return selected
    return await client.post(
        f'/api/session/{session_id}/prompt',
        json={'text': body.get('text', ''), 'delivery': 'steer'},
    )


async def _interrupt_opencode_session(client: httpx.AsyncClient, session_id: str) -> httpx.Response:
    """Stop a running OpenCode 2.x session execution."""
    return await client.post(f'/api/session/{session_id}/interrupt')


async def _open_session(title: str | None = None, *, raise_auth: bool = False) -> str | None:
    """Create a session on the box and return its id, or None if the box refused."""

    body: dict[str, Any] = {'title': title} if title else {}
    try:
        session = _api_data(await _request('POST', '/api/session', json_body=body))
    except HTTPException as error:
        if raise_auth and error.status_code in (401, 403):
            raise
        logger.warning('could not open a session on the agent box: %s', error.detail)
        return None
    session_id = session.get('id') if isinstance(session, dict) else None
    return session_id if isinstance(session_id, str) and session_id else None


RECOVERY_TTL = 300.0
_recoveries: dict[str, tuple[str, float]] = {}


async def _replace_lost_session(gone_id: str, title: str | None = None, *, fresh: bool = False) -> str | None:
    """The old id is gone (box restarted). Open a new session and remember the pairing.

    Remembering it matters: a page load and the prompt that follows both arrive
    with the same dead id, and without the cache each one paid a round trip and
    left an empty session behind.
    """

    if not fresh:
        cached = _recoveries.get(gone_id)
        if cached and time.time() - cached[1] < RECOVERY_TTL:
            return cached[0]
    _recoveries.pop(gone_id, None)
    replacement = await _open_session(title)
    if replacement:
        _recoveries[gone_id] = (replacement, time.time())
        if len(_recoveries) > 64:  # bounded: this is a session cache, not a store
            oldest = min(_recoveries, key=lambda key: _recoveries[key][1])
            _recoveries.pop(oldest, None)
        logger.warning('agent box lost session %s (restart?); continuing as %s', gone_id, replacement)
    return replacement


STATE_DENIED_TTL = 300.0
_state_denied: tuple[str, float] | None = None  # (token we sent, when it was refused)
_last_relay_mode: str | None = None
_mcp_verified_at: float = 0.0

# The panel re-polls /api/agent/status every 5s while a sleeping box wakes, and
# one poll makes three sequential cross-service probes. Reusing the answer for
# a few seconds keeps the probe order (one at a time, no edge burst) while
# removing most of that traffic on a free-tier deployment. Opt-in: the default
# keeps the always-fresh behaviour and the existing status tests.
_status_cache: dict[str, Any] | None = None
_status_cache_at = 0.0


def _status_cache_seconds() -> float:
    raw = (os.getenv('AGENT_STATUS_CACHE_SECONDS') or '').strip()
    if not raw:
        return 0.0
    try:
        value = float(raw)
    except ValueError:
        return 0.0
    return min(max(value, 0.0), 300.0)


def _invalidate_status_cache() -> None:
    global _status_cache, _status_cache_at
    _status_cache = None
    _status_cache_at = 0.0

# Direct-mode failover order when the box's default model (opencode/big-pickle)
# is throttled or hits its free-usage limit: the other free models the built-in
# `opencode` provider actually offers. `nemotron-3-ultra-free` is a relay
# catalog entry but the direct provider rejects it with ProviderModelNotFoundError
# ("Did you mean: nemotron-3.5-lightning-free, nemotron-3.5-super-vl-free,
# beam-free?"), so it must not appear here.
DIRECT_FALLBACK_MODELS = (
    'nemotron-3.5-lightning-free',
    'glm-5.3-flash-free',
    'deepseek-v4.1-flash-free',
    'mimo-v2.6-flash-free',
    'flint-40b-free',
    'beam-free',
    'nemotron-3.5-super-vl-free',
)
# The free-tier cap is shared across free models (and enforced upstream per
# account/IP), so when a *second* model also answers "free usage limit",
# cycling the remaining ones only burns ~30s of abort/resend per turn. Try
# one switch (covers a single model being individually exhausted), then fail.
MAX_FREE_LIMIT_SWITCHES = 1

# OpenCode's tools are unrestricted (see deployment/agent-box/opencode.jsonc),
# so a bad completion can retry the same failing command or MCP call forever.
# Allowing that is fine; allowing it *silently* is not. When the same tool
# fails with the same message this many times in one turn, the bridge aborts
# the turn and tells the user what kept failing instead of looping.
DEFAULT_REPEAT_FAILURE_LIMIT = 15
MAX_REPEAT_FAILURE_LIMIT = 15


def _repeat_failure_limit() -> int:
    raw = (os.getenv('AGENT_REPEAT_FAILURE_LIMIT') or '').strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_REPEAT_FAILURE_LIMIT
    # Keep headless OpenCode from retrying an identical failure indefinitely,
    # while honoring the requested 15-attempt ceiling. Invalid/too-low values
    # fall back to the default; excessive values are capped, never unbounded.
    if value < 2:
        return DEFAULT_REPEAT_FAILURE_LIMIT
    return min(value, MAX_REPEAT_FAILURE_LIMIT)


class RepeatFailureGuard:
    """Abort a turn that keeps hitting the same tool failure.

    Counts `(tool, normalised error)` pairs seen in a single turn. Nothing is
    capped on the succeeded path: the agent may run as many tools as it likes.
    """

    def __init__(self, limit: int | None = None) -> None:
        self.limit = limit if limit is not None else _repeat_failure_limit()
        self.failures: dict[tuple[str, str], int] = {}

    def observe(self, event: dict) -> str | None:
        """Return a user-facing stop message once a failure repeats too often."""

        if event.get('type') != 'message.part.updated':
            return None
        part = (event.get('properties') or {}).get('part')
        if not isinstance(part, dict) or part.get('type') != 'tool':
            return None
        state = part.get('state') if isinstance(part.get('state'), dict) else {}
        if state.get('status') != 'error':
            return None
        name = str(part.get('tool') or part.get('name') or 'tool')
        message = _extract_opencode_error(state.get('error')) or 'the tool failed without a message'
        key = (name, ' '.join(message.lower().split())[:200])
        count = self.failures.get(key, 0) + 1
        self.failures[key] = count
        if count < self.limit:
            return None
        return (
            f'`{name}` failed {count} times in this turn with the same error: '
            f'{message[:400]} — stopped here instead of retrying again. '
            'Fix the cause (or rephrase the request) and resend.'
        )


def _remember_relay_mode(mode: Any) -> None:
    global _last_relay_mode
    if isinstance(mode, str) and mode in ('relay', 'direct'):
        _last_relay_mode = mode


def _effective_provider_id() -> str:
    explicit = (os.getenv('RELAY_PROVIDER_ID') or '').strip()
    if explicit:
        return explicit
    if _last_relay_mode == 'direct':
        return 'opencode'
    return 'wireup-relay'


async def _ensure_mcp_connected(client: httpx.AsyncClient) -> None:
    """Reconnect OpenCode's remote WireUp MCP client if it failed while backend was waking."""

    global _mcp_verified_at
    auto_env = (os.getenv('AGENT_BOX_AUTO_CONNECT_MCP') or '').strip().lower()
    if auto_env in ('0', 'false', 'no'):
        return
    if _new_client is not _DEFAULT_NEW_CLIENT and auto_env not in ('1', 'true', 'yes'):
        return
    if time.monotonic() - _mcp_verified_at < 60.0:
        return
    try:
        # OpenCode 2.x moved the MCP inventory under /api and returns a
        # location envelope with an array of servers, not a name -> info map.
        res = await client.get('/api/mcp', timeout=4.0)
        if res.status_code != 200:
            return
        servers = _api_data(res.json())
        if isinstance(servers, list):
            wireup_info = next(
                (item for item in servers
                 if isinstance(item, dict) and item.get('name') == 'wireup'),
                None,
            )
        elif isinstance(servers, dict):
            wireup_info = servers.get('wireup')
        else:
            return
        if wireup_info is None:
            return
        if wireup_info.get('status') == 'connected':
            _mcp_verified_at = time.monotonic()
            return
        logger.warning('agent box MCP wireup status=%s; triggering /api/experimental/mcp/wireup/connect',
                       wireup_info.get('status'))
        reconnect = await client.post('/api/experimental/mcp/wireup/connect', json={}, timeout=10.0)
        if reconnect.status_code in (200, 204):
            _mcp_verified_at = time.monotonic()
            logger.info('agent box MCP wireup reconnected successfully')
    except Exception as exc:
        logger.debug('MCP auto-connect check skipped: %s', exc)


async def _relay_state(relay_url: str) -> dict[str, Any] | None:
    """Per-model state, or the counts from /health when /state refuses our token.

    A 401 is remembered for a few minutes: retrying it on every status poll cost
    a second round trip nobody was going to win.
    """

    global _state_denied
    token = _relay_token()
    client = _client(relay_url)
    refused = _state_denied is not None and _state_denied[0] == token and time.time() - _state_denied[1] < STATE_DENIED_TTL
    if refused:
        return await _relay_summary(client)

    headers = {'authorization': f'Bearer {token}'} if token else {}
    try:
        response = await client.get('/state', headers=headers)
    except httpx.HTTPError as error:
        return {'error': f'relay unreachable: {error}'}
    if response.status_code == 200:
        _state_denied = None
        try:
            snapshot = response.json()
        except ValueError:
            # Not the relay answering (for example a local OpenCode server
            # without a relay, whose web UI catch-all serves HTML here).
            return {'error': 'relay returned a non-JSON body'}
        if isinstance(snapshot, dict):
            _remember_relay_mode(snapshot.get('mode'))
            return snapshot
        return {}
    if is_cloudflare_challenge(response.status_code, response.headers, response.content):
        return {'error': upstream_http_error('Model relay', response.status_code, response.headers, response.content)}
    if response.status_code in (401, 403):
        _state_denied = (token, time.time())
        return await _relay_summary(client)
    if response.status_code == 429:
        return {'error': upstream_http_error('Model relay', response.status_code, response.headers, response.content)}
    return {'error': f'relay returned HTTP {response.status_code}'}


async def _relay_summary(client: httpx.AsyncClient) -> dict[str, Any]:
    """Reduce a token-protected relay to what its public /health still says."""

    try:
        response = await client.get('/health')
        if is_cloudflare_challenge(response.status_code, response.headers, response.content) or response.status_code == 429:
            return {'error': upstream_http_error('Model relay', response.status_code, response.headers, response.content)}
        health = response.json() if response.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        health = {}
    if not isinstance(health, dict) or not health:
        return {'error': f'relay returned HTTP 401 — {RELAY_TOKEN_HINT}'}
    _remember_relay_mode(health.get('mode'))
    return {
        'partial': True,
        'warning': RELAY_TOKEN_HINT,
        'serving': health.get('serving'),
        'mode': health.get('mode'),
        'policy_blocked': bool(health.get('policy_blocked')),
        'configured_count': int(health.get('configured') or 0),
        'available_count': int(health.get('available') or 0),
        # Nothing per-model is visible without the token; keep the shape stable.
        'available': [],
        'configured': [],
        'locked': [],
        'models': [],
        'rotation': [],
        'switches': 0,
        'failovers': 0,
        'degraded_serves': 0,
    }


# --- models ----------------------------------------------------------------
_WORKSPACE_PREFIX_RE = re.compile(r'^\[Active WireUp project_id:[^\n]*\]\s*\n+')


class Prompt(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_PROMPT_CHARS)
    model: str | None = Field(default=None, max_length=200)
    project_id: str | None = Field(default=None, max_length=64)
    project_name: str | None = Field(default=None, max_length=200)
    # Which runtime answers: 'opencode' (default) or 'bedrock' (AWS, standalone).
    provider: str | None = Field(default=None, max_length=30)


def _clean_user_prompt(text: str) -> str:
    """Strip any internal workspace routing header so user transcripts stay clean."""

    cleaned = _WORKSPACE_PREFIX_RE.sub('', text or '').strip()
    return cleaned or text


def _opencode_prompt_text(payload: Prompt) -> str:
    """Build the OpenCode prompt, attaching active project context server-side only."""

    return _clean_user_prompt(payload.text)


class NewSession(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    project_id: str | None = Field(default=None, max_length=64)
    project_name: str | None = Field(default=None, max_length=200)


@router.get('/status', dependencies=[Depends(require_agent_access)])
async def status():
    """Box health, with an optional short cache (AGENT_STATUS_CACHE_SECONDS)."""
    global _status_cache, _status_cache_at
    ttl = _status_cache_seconds()
    if ttl > 0 and _status_cache is not None and time.monotonic() - _status_cache_at < ttl:
        return {**_status_cache, 'cached': True}
    payload = await _status_probe()
    if ttl > 0:
        _status_cache = payload
        _status_cache_at = time.monotonic()
    return payload


async def _status_probe() -> dict[str, Any]:
    payload: dict[str, Any] = {
        'configured': configured(),
        'box_url': _base_url() or None,
        'healthy': False,
        'version': None,
        'relay': None,
        'error': None,
        # AWS Bedrock runs in this backend (no box), so it reports even when
        # the OpenCode box is unconfigured or asleep.
        'bedrock': bedrock_provider.status() | {
            # How Bedrock chat is served right now: through the OpenCode box
            # (richer agent loop) when one is configured, else Converse here.
            'via': 'opencode' if configured() else 'standalone',
            # With a box configured the turn's AWS credentials live on the box,
            # which this process cannot inspect — so "configured" must not gate
            # the selector. `sendable` says a turn can still be attempted.
            'routed_via_box': configured(),
            'sendable': bedrock_provider.configured() or configured(),
        },
    }
    if not configured():
        payload['error'] = 'OPENCODE_BASE_URL is not set.'
        return payload

    # OpenCode and the relay share one public Render origin by default. Keep
    # these probes sequential so one status poll does not burst three requests
    # through the same edge rate limiter.
    client = _client()
    # OpenCode 2.x moved its health and config APIs under /api.
    try:
        health = await client.get('/api/info')
    except Exception as error:
        health = error
    try:
        providers = await client.get('/api/config')
    except Exception as error:
        providers = error
    relay_url = _relay_url()
    if relay_url:
        payload['relay'] = await _relay_state(relay_url)
    if isinstance(health, BaseException):
        await _drop_client()
        payload['error'] = f'Agent box unreachable: {health}'
        return payload
    if isinstance(providers, BaseException):
        providers = None

    try:
        info = _api_data(health.json()) if health.status_code == 200 else {}
    except ValueError:
        info = {}
    payload['healthy'] = health.status_code == 200 and isinstance(info, dict)
    payload['version'] = info.get('version') if isinstance(info, dict) else None
    if is_cloudflare_challenge(health.status_code, health.headers, health.content) or health.status_code == 429:
        payload['error'] = upstream_http_error('Agent box health probe', health.status_code, health.headers, health.content)
    elif health.status_code == 401:
        payload['error'] = 'The agent box rejected the bridge credentials (check OPENCODE_SERVER_PASSWORD).'
    elif health.status_code >= 400:
        payload['error'] = f'The OpenCode server-info endpoint returned HTTP {health.status_code}.'

    if providers is not None and not payload['error'] and (
        is_cloudflare_challenge(providers.status_code, providers.headers, providers.content)
        or providers.status_code == 429
    ):
        payload['error'] = upstream_http_error(
            'Agent box config probe', providers.status_code, providers.headers, providers.content,
        )

    try:
        config_data = providers.json() if providers is not None and providers.status_code == 200 else {}
    except ValueError:
        config_data = {}
    payload['model'] = _configured_model(config_data)
    # Whether a conversation can be saved at all: the panel shows this, so a
    # lost transcript is never a mystery.
    payload['history'] = {'database': await agent_threads.available()}
    return payload


@router.get('/latency', dependencies=[Depends(require_agent_access)])
async def latency():
    """Rolling MCP tool and agent turn timings for this backend process.

    Use this before changing the deployment: it separates "the model/relay is
    slow" (high turns.ttfb_ms) from "twenty sequential tool round trips"
    (high turns.tool_calls_per_turn and tools.p95_ms).
    """
    return agent_latency.snapshot()


@router.post('/models/reset', dependencies=[Depends(require_agent_access)])
async def reset_models(request: Request):
    relay_url = _relay_url()
    if not relay_url:
        raise HTTPException(503, 'No relay is configured (set RELAY_URL).')
    try:
        body = await request.json()
    except Exception:
        body = {}
    headers = {}
    token = _relay_token()
    if token:
        headers['authorization'] = f'Bearer {token}'
    try:
        response = await _client(relay_url).post('/state/reset', json=body if isinstance(body, dict) else {}, headers=headers)
    except httpx.HTTPError as error:
        raise HTTPException(502, f'The relay did not answer ({error}).') from error
    if response.status_code >= 400:
        raise HTTPException(502, f'Relay returned HTTP {response.status_code}: {response.text[:300]}')
    _invalidate_status_cache()
    return response.json()


@router.get('/sessions', dependencies=[Depends(require_agent_access)])
async def list_sessions(limit: int = 20):
    _reject_legacy_direct_sessions()
    sessions = _api_data(await _request('GET', '/api/session'))
    if not isinstance(sessions, list):
        return {'sessions': []}
    trimmed = []
    for session in sessions[: max(1, min(limit, 100))]:
        trimmed.append({
            'id': session.get('id'),
            'title': session.get('title'),
            'updated': (session.get('time') or {}).get('updated'),
            'created': (session.get('time') or {}).get('created'),
            'model': session.get('model'),
        })
    return {'sessions': trimmed}


@router.post('/sessions', dependencies=[Depends(require_agent_access)])
async def create_session(payload: NewSession):
    _reject_legacy_direct_sessions()
    body: dict[str, Any] = {}
    if payload.title:
        body['title'] = payload.title
    session = _api_data(await _request('POST', '/api/session', json_body=body))
    return {'session': session}


@router.get('/sessions/{session_id}/messages', dependencies=[Depends(require_agent_access)])
async def transcript(session_id: str, limit: int = 60):
    _reject_legacy_direct_sessions()
    try:
        messages = _api_data(await _request(
            'GET', f'/api/session/{session_id}/context',
        ))
    except HTTPException as error:
        if error.status_code != SESSION_GONE:
            raise
        # Do not invent a session here: the chat opens one when it next sends a
        # prompt. A page load then costs one round trip instead of two and leaves
        # no empty session behind.
        logger.warning('agent box has no session %s (restart?); the next prompt will open one', session_id)
        return {'session_id': None, 'replaced_from': session_id, 'messages': []}
    return {'session_id': session_id, 'messages': messages if isinstance(messages, list) else []}


@router.post('/sessions/{session_id}/abort', dependencies=[Depends(require_agent_access)])
async def abort(session_id: str):
    _reject_legacy_direct_sessions()
    try:
        result = await _request('POST', f'/api/session/{session_id}/interrupt')
    except HTTPException as error:
        if error.status_code != SESSION_GONE:
            raise
        # Nothing to stop: the session vanished with the last box restart.
        return {'ok': True, 'expired': True, 'result': None}
    return {'ok': True, 'result': result}


async def _read_response_excerpt(response: httpx.Response, limit: int = 8192) -> bytes:
    """Read only a bounded error body, since edge challenge pages can be large."""
    body = bytearray()
    async for chunk in response.aiter_bytes():
        body.extend(chunk[:limit - len(body)])
        if len(body) >= limit:
            break
    return bytes(body)


def _event_frame(event: dict) -> str:
    return f"event: {event.get('type', 'message')}\ndata: {json.dumps(event, default=str)}\n\n"


def _normalize_opencode_event(event: dict, models: dict[str, dict] | None = None) -> dict | None:
    """Translate OpenCode 2.x typed events into the bridge's stable event contract."""
    if not isinstance(event, dict):
        return None
    if isinstance(event.get('properties'), dict):
        return event
    data = event.get('data')
    if not isinstance(data, dict):
        if event.get('type') == 'server.connected':
            return {'type': 'server.heartbeat', 'properties': {}}
        return event

    kind = event.get('type')
    session_id = data.get('sessionID')
    if kind == 'session.text.delta':
        return {'type': 'message.part.delta', 'properties': {
            'sessionID': session_id, 'messageID': data.get('assistantMessageID'),
            'partID': f"text-{data.get('ordinal', 0)}", 'field': 'text', 'delta': data.get('delta', ''),
        }}
    if kind == 'session.reasoning.delta':
        return {'type': 'message.part.delta', 'properties': {
            'sessionID': session_id, 'messageID': data.get('assistantMessageID'),
            'partID': f"reasoning-{data.get('ordinal', 0)}", 'field': 'reasoning', 'delta': data.get('delta', ''),
        }}
    if kind == 'session.text.ended':
        return {'type': 'message.part.updated', 'properties': {
            'sessionID': session_id, 'messageID': data.get('assistantMessageID'),
            'part': {'id': f"text-{data.get('ordinal', 0)}", 'type': 'text', 'text': data.get('text', '')},
        }}
    if kind == 'session.tool.called':
        metadata = data.get('metadata') if isinstance(data.get('metadata'), dict) else {}
        state = {'status': 'running', 'input': data.get('input')}
        title = metadata.get('title') or metadata.get('summary')
        if isinstance(title, str):
            state['title'] = title
        return {'type': 'message.part.updated', 'properties': {
            'sessionID': session_id, 'messageID': data.get('assistantMessageID'),
            'part': {'id': data.get('id'), 'type': 'tool', 'tool': data.get('name'), 'state': state},
        }}
    if kind in ('session.tool.success', 'session.tool.failed'):
        failed = kind.endswith('.failed')
        metadata = data.get('metadata') if isinstance(data.get('metadata'), dict) else {}
        state = {'status': 'error' if failed else 'completed', 'input': data.get('input'), 'output': data.get('content')}
        title = metadata.get('title') or metadata.get('summary')
        if isinstance(title, str):
            state['title'] = title
        if failed:
            error = data.get('error')
            state['error'] = error.get('message') if isinstance(error, dict) else error
        return {'type': 'message.part.updated', 'properties': {
            'sessionID': session_id, 'messageID': data.get('assistantMessageID'),
            'part': {'id': data.get('id'), 'type': 'tool', 'tool': data.get('name'), 'state': state},
        }}
    if kind == 'session.retry.scheduled':
        error = data.get('error')
        message = _extract_opencode_error(error) or str(error or '')
        return {'type': 'session.status', 'properties': {
            'sessionID': session_id,
            'status': {'type': 'retry', 'attempt': data.get('attempt', 1), 'message': message},
        }}
    if kind == 'session.execution.started':
        return {'type': 'session.status', 'properties': {'sessionID': session_id, 'status': {'type': 'busy'}}}
    if kind in ('session.execution.succeeded', 'session.execution.interrupted'):
        return {'type': 'session.idle', 'properties': {'sessionID': session_id}}
    if kind == 'session.execution.failed':
        return {'type': 'session.error', 'properties': {'sessionID': session_id, 'error': data.get('error')}}
    if kind == 'session.step.started':
        model = data.get('model') if isinstance(data.get('model'), dict) else {}
        message_id = data.get('assistantMessageID')
        if models is not None and isinstance(message_id, str):
            models[message_id] = model
        return {'type': 'message.updated', 'properties': {'sessionID': session_id, 'info': {
            'id': message_id, 'role': 'assistant',
            'modelID': model.get('id') or model.get('modelID'), 'providerID': model.get('providerID'),
        }}}
    if kind == 'session.step.ended':
        message_id = data.get('assistantMessageID')
        model = (models or {}).get(message_id, {})
        return {'type': 'message.updated', 'properties': {'sessionID': session_id, 'info': {
            'id': message_id, 'role': 'assistant',
            'modelID': model.get('id') or model.get('modelID'), 'providerID': model.get('providerID'),
            'cost': data.get('cost'), 'tokens': data.get('tokens'),
        }}}
    if kind == 'session.step.failed':
        error = data.get('error')
        message = _extract_opencode_error(error) or str(error or '')
        return {'type': 'session.status', 'properties': {
            'sessionID': session_id, 'status': {'type': 'retry', 'attempt': 1, 'message': message},
        }}
    return {'type': kind, 'properties': data}


def _relevant(event: dict, session_id: str) -> bool:
    properties = event.get('properties') or {}
    owner = properties.get('sessionID')
    if owner is None and isinstance(properties.get('info'), dict):
        owner = properties['info'].get('sessionID')
    if owner is None and isinstance(properties.get('part'), dict):
        owner = properties['part'].get('sessionID')
    # The OpenCode event stream is server-wide. Never forward an unscoped frame
    # into a tenant-owned thread: every session event must identify its exact
    # persisted box session, otherwise it cannot safely be attributed.
    return owner == session_id


def _extract_opencode_error(error_obj: Any) -> str | None:
    if not isinstance(error_obj, dict):
        return None
    direct = error_obj.get('message')
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    nested = error_obj.get('data')
    if isinstance(nested, dict) and isinstance(nested.get('message'), str) and nested['message'].strip():
        return nested['message'].strip()
    return None


def _terminal_retry_error(event: dict) -> tuple[str | None, str]:
    """Return `(fatal_error_message, reason)` when OpenCode enters an unrecoverable retry sleep."""

    if event.get('type') != 'session.status':
        return None, ''
    properties = event.get('properties') or {}
    st = properties.get('status') if isinstance(properties.get('status'), dict) else {}
    if st.get('type') != 'retry':
        return None, ''
    attempt = int(st.get('attempt') or 1)
    msg = str(st.get('message') or 'Upstream model rate-limited or unreachable.').strip()
    action = st.get('action') if isinstance(st.get('action'), dict) else {}
    reason = str(action.get('reason') or '').strip()
    provider = str(action.get('provider') or '').strip()
    next_ms = st.get('next')
    wait_s = (
        max(0.0, (float(next_ms) / 1000.0) - time.time())
        if isinstance(next_ms, (int, float)) and next_ms > 1_000_000_000_000
        else 0.0
    )
    if reason == 'free_tier_limit':
        if provider == 'wireup-relay':
            return (
                f'{msg} — Set RELAY_MODE=direct on wireup-agent-box so OpenCode calls its free models directly, '
                'or check OPENCODE_API_KEY.',
                reason,
            )
        return (
            f'{msg} — Auto-switching could not find a free model with quota left. '
            'Wait for the free quota to reset, pick a different model above, or '
            'subscribe to OpenCode Go.',
            reason,
        )
    if wait_s > 25.0 or attempt >= 3:
        return (f'Model unavailable after {attempt} attempt(s): {msg}', reason or 'retry_exhausted')
    return None, reason


def _is_free_limit_event(event: dict) -> bool:
    """True when a session.error is OpenCode's free-usage limit, however shaped."""

    properties = event.get('properties') or {}
    error_obj = properties.get('error')
    text = _extract_opencode_error(error_obj) or ''
    name = str(error_obj.get('name') or '') if isinstance(error_obj, dict) else ''
    lowered = f'{name} {text}'.lower()
    return 'free usage limit' in lowered or 'freeusagelimit' in lowered or 'gousagelimit' in lowered


def _retry_provider(event: dict) -> str:
    """Which provider a session.status retry blames ('' when unspecified)."""

    properties = event.get('properties') or {}
    st = properties.get('status') if isinstance(properties.get('status'), dict) else {}
    action = st.get('action') if isinstance(st.get('action'), dict) else {}
    return str(action.get('provider') or '').strip()


def _event_message_id(event: dict) -> str | None:
    properties = event.get('properties') or {}
    msg_id = properties.get('messageID')
    if not msg_id and isinstance(properties.get('info'), dict):
        msg_id = properties['info'].get('id')
    if not msg_id and isinstance(properties.get('part'), dict):
        msg_id = properties['part'].get('messageID')
    return msg_id if isinstance(msg_id, str) and msg_id else None


def _is_user_turn_echo(
    event: dict,
    user_message_ids: set[str],
    assistant_message_ids: set[str],
    sent_prompt: str,
) -> bool:
    """Filter OpenCode's echoed user-prompt SSE frames so only assistant output streams."""

    kind = event.get('type')
    properties = event.get('properties') or {}
    msg_id = _event_message_id(event)

    if kind == 'message.updated':
        info = properties.get('info') if isinstance(properties.get('info'), dict) else {}
        role = info.get('role')
        if role == 'user':
            if msg_id:
                user_message_ids.add(msg_id)
            return True
        if role == 'assistant' and msg_id:
            assistant_message_ids.add(msg_id)
        return False

    if msg_id and msg_id in user_message_ids:
        return True

    if kind == 'message.part.delta':
        if msg_id:
            assistant_message_ids.add(msg_id)
        return False

    if kind == 'message.part.updated':
        part = properties.get('part') if isinstance(properties.get('part'), dict) else {}
        if part.get('type') == 'text' and isinstance(part.get('text'), str):
            text_val = part['text']
            if text_val.lstrip().startswith('[Active WireUp project_id:'):
                if msg_id:
                    user_message_ids.add(msg_id)
                return True
            if (
                sent_prompt
                and text_val == sent_prompt
                and (not msg_id or msg_id not in assistant_message_ids)
                and not assistant_message_ids
            ):
                if msg_id:
                    user_message_ids.add(msg_id)
                return True
        elif part.get('type') == 'tool' and msg_id:
            assistant_message_ids.add(msg_id)

    return False


@router.post('/sessions/{session_id}/messages', dependencies=[Depends(require_agent_access)])
async def prompt_agent(session_id: str, payload: Prompt):
    _reject_legacy_direct_sessions()
    """Send a prompt and stream that session's events until the turn goes idle."""

    _ensure_configured()
    opencode_text = _opencode_prompt_text(payload)
    body: dict[str, Any] = {'text': opencode_text}
    if payload.model and payload.model != 'auto':
        body['model'] = {'providerID': _effective_provider_id(), 'id': payload.model}
    turn_ceiling = _turn_timeout()

    async def stream() -> AsyncIterator[str | bytes]:
        started = False
        user_message_ids: set[str] = set()
        assistant_message_ids: set[str] = set()
        direct_fallbacks = (
            list(DIRECT_FALLBACK_MODELS)
            if _last_relay_mode == 'direct' and (not payload.model or payload.model == 'auto')
            else []
        )
        free_limit_switches = 0
        failure_guard = RepeatFailureGuard()
        opencode_models: dict[str, dict] = {}
        deadline = asyncio.get_event_loop().time() + turn_ceiling
        try:
            wake_deadline = time.monotonic() + _wake_timeout()
            wake_delay = 1.0
            while True:
                try:
                    async with _new_client(timeout=httpx.Timeout(30.0, read=turn_ceiling, write=30.0, pool=30.0)) as client:
                        async with client.stream('GET', '/api/event', headers={'accept': 'text/event-stream'}) as events:
                            if events.status_code in TRANSIENT_WAKE_STATUSES and time.monotonic() < wake_deadline:
                                yield b': waking\n\n'
                                await asyncio.sleep(min(wake_delay, max(0.2, wake_deadline - time.monotonic())))
                                wake_delay = min(wake_delay * 1.6, 3.0)
                                continue
                            if events.status_code >= 400:
                                event_body = await _read_response_excerpt(events)
                                if is_cloudflare_challenge(events.status_code, events.headers, event_body) or events.status_code == 429:
                                    message = upstream_http_error('Agent box event stream', events.status_code, events.headers, event_body)
                                else:
                                    detail = event_body[:300].decode('utf-8', 'replace')
                                    message = f'The agent box refused the event stream (HTTP {events.status_code}): {detail}'
                                yield _event_frame({'type': 'bridge.error', 'properties': {'message': message}})
                                return
                            await _ensure_mcp_connected(client)
                            target = session_id
                            sent = await _send_opencode_prompt(client, target, body)
                            attempts = 0
                            while sent.status_code == SESSION_GONE and attempts < 2:
                                # The box restarted and took the session with it. Open a new
                                # one, tell the browser which id to use from now on, retry.
                                attempts += 1
                                replacement = await _replace_lost_session(session_id, fresh=attempts > 1)
                                if not replacement:
                                    break
                                target = replacement
                                yield _event_frame({'type': 'bridge.session_replaced', 'properties': {
                                    'sessionID': replacement,
                                    'replacedFrom': session_id,
                                    'message': 'The agent box restarted and dropped the old session; '
                                               'this turn continued in a new one.',
                                }})
                                sent = await _send_opencode_prompt(client, target, body)
                            started = sent.status_code in (200, 202, 204)
                            if not started:
                                detail = (await sent.aread())[:400].decode('utf-8', 'replace')
                                yield _event_frame({'type': 'bridge.error', 'properties': {
                                    'message': f'The agent box rejected the prompt (HTTP {sent.status_code}): {detail}',
                                }})
                                return
                            yield _event_frame({'type': 'bridge.prompt_accepted',
                                                'properties': {'sessionID': target, 'model': payload.model or 'auto'}})

                            iterator = events.aiter_lines()
                            suppress_idle_once = False
                            while True:
                                if asyncio.get_event_loop().time() > deadline:
                                    yield _event_frame({'type': 'bridge.timeout', 'properties': {
                                        'message': f'The turn exceeded {int(turn_ceiling)}s; it keeps running on the box. '
                                                   'Reconnect or abort it.',
                                    }})
                                    return
                                try:
                                    line = await asyncio.wait_for(iterator.__anext__(), timeout=HEARTBEAT_SECONDS)
                                except asyncio.TimeoutError:
                                    yield b': keep-alive\n\n'
                                    continue
                                except StopAsyncIteration:
                                    break
                                if not line.startswith('data: '):
                                    continue
                                try:
                                    event = json.loads(line[6:])
                                except ValueError:
                                    continue
                                if not isinstance(event, dict):
                                    continue
                                event = _normalize_opencode_event(event, opencode_models)
                                if not isinstance(event, dict):
                                    continue
                                kind = event.get('type')
                                if kind in ('server.heartbeat', 'server.connected'):
                                    continue
                                if not _relevant(event, target):
                                    continue
                                if _is_user_turn_echo(event, user_message_ids, assistant_message_ids, opencode_text):
                                    continue
                                repeated = failure_guard.observe(event)
                                if repeated:
                                    # The same tool failure keeps repeating: stop the
                                    # turn and say so instead of letting it loop.
                                    logger.warning('aborting %s after repeated tool failure', target)
                                    try:
                                        await _interrupt_opencode_session(client, target)
                                    except httpx.HTTPError:
                                        pass
                                    yield _event_frame(event).encode('utf-8')
                                    yield _event_frame({'type': 'bridge.error', 'properties': {
                                        'message': repeated,
                                    }}).encode('utf-8')
                                    return
                                if kind == 'session.status':
                                    fatal_err, reason = _terminal_retry_error(event)
                                    st_obj = (event.get('properties') or {}).get('status') or {}
                                    # A free-tier limit on the relay provider is
                                    # account-level (switching cannot help), but
                                    # in direct mode each free model has its own
                                    # bucket: an exhausted big-pickle must fail
                                    # over to the next free model, not die.
                                    free_tier_switchable = (
                                        reason == 'free_tier_limit'
                                        and _retry_provider(event) != 'wireup-relay'
                                        and free_limit_switches < MAX_FREE_LIMIT_SWITCHES
                                    )
                                    if (
                                        isinstance(st_obj, dict)
                                        and st_obj.get('type') == 'retry'
                                        and direct_fallbacks
                                        and (reason != 'free_tier_limit' or free_tier_switchable)
                                    ):
                                        next_model = direct_fallbacks.pop(0)
                                        if reason == 'free_tier_limit':
                                            free_limit_switches += 1
                                        logger.warning(
                                            'direct-mode model retry on %s (%s); failing over to %s',
                                            target, st_obj.get('message'), next_model,
                                        )
                                        try:
                                            await _interrupt_opencode_session(client, target)
                                            retry_sent = await _send_opencode_prompt(
                                                client, target, body,
                                                model={'providerID': 'opencode', 'id': next_model},
                                            )
                                            if retry_sent.status_code in (200, 202, 204):
                                                suppress_idle_once = True
                                                yield _event_frame({
                                                    'type': 'session.status',
                                                    'properties': {
                                                        'sessionID': target,
                                                        'status': {
                                                            'type': 'retry',
                                                            'attempt': 1,
                                                            'message': f'Switching to {next_model}…',
                                                        },
                                                    },
                                                }).encode('utf-8')
                                                continue
                                        except httpx.HTTPError:
                                            pass
                                    if fatal_err:
                                        try:
                                            await _interrupt_opencode_session(client, target)
                                        except httpx.HTTPError:
                                            pass
                                        yield _event_frame(event).encode('utf-8')
                                        yield _event_frame({'type': 'bridge.error', 'properties': {'message': fatal_err}}).encode('utf-8')
                                        return
                                if kind == 'session.idle' and suppress_idle_once:
                                    suppress_idle_once = False
                                    continue
                                if (
                                    kind == 'session.error' and direct_fallbacks
                                    and free_limit_switches < MAX_FREE_LIMIT_SWITCHES
                                    and _is_free_limit_event(event)
                                ):
                                    # Some box versions surface the free limit as a
                                    # terminal session.error instead of a retry
                                    # status. Same remedy in direct mode: resend
                                    # the prompt on the next free model.
                                    next_model = direct_fallbacks.pop(0)
                                    free_limit_switches += 1
                                    logger.warning(
                                        'direct-mode free-limit session error on %s; failing over to %s',
                                        target, next_model,
                                    )
                                    try:
                                        await _interrupt_opencode_session(client, target)
                                        retry_sent = await _send_opencode_prompt(
                                            client, target, body,
                                            model={'providerID': 'opencode', 'id': next_model},
                                        )
                                        if retry_sent.status_code in (200, 202, 204):
                                            suppress_idle_once = True
                                            yield _event_frame({
                                                'type': 'session.status',
                                                'properties': {
                                                    'sessionID': target,
                                                    'status': {
                                                        'type': 'retry',
                                                        'attempt': 1,
                                                        'message': f'Switching to {next_model}…',
                                                    },
                                                },
                                            }).encode('utf-8')
                                            continue
                                    except httpx.HTTPError:
                                        pass
                                yield _event_frame(event).encode('utf-8')
                                if kind in ('session.idle', 'session.error'):
                                    return
                            break
                except httpx.HTTPError:
                    if not started and time.monotonic() < wake_deadline:
                        await _drop_client()
                        yield b': waking\n\n'
                        await asyncio.sleep(min(wake_delay, max(0.2, wake_deadline - time.monotonic())))
                        wake_delay = min(wake_delay * 1.6, 3.0)
                        continue
                    raise
        except httpx.HTTPError as error:
            logger.warning('agent box stream failed for %s: %s', session_id, error)
            yield _event_frame({'type': 'bridge.error', 'properties': {
                'message': f'Lost the agent box connection: {error}',
            }}).encode('utf-8')
        finally:
            if not started:
                logger.warning('agent box prompt for %s never started', session_id)

    return StreamingResponse(stream(), media_type='text/event-stream', headers={
        'cache-control': 'no-cache',
        'connection': 'keep-alive',
        'x-accel-buffering': 'no',
    })


# --- saved conversations ---------------------------------------------------
async def _enforce_budget(owner: str | None) -> None:
    """Refuse a metered turn once the account has reached its lifetime cap.

    Metered models (AWS Bedrock) bill the deployment owner's AWS account, so
    the cap has to hold before the turn starts. A database that cannot be
    reached must never block a turn: the cap is a billing guard, not an
    availability gate, so only a genuine over-cap raises.
    """

    if not owner or not owner.startswith('user:'):
        return  # loopback / service callers are not attributable to an account
    try:
        import backend.wireup.accounts.budget as budget
        from backend.wireup.core.database import AsyncSessionLocal
    except Exception:  # pragma: no cover - import guard
        return
    try:
        async with AsyncSessionLocal() as db:
            await budget.enforce_for_owner(db, owner)
    except HTTPException:
        raise
    except Exception:
        logger.warning('budget pre-flight check failed; allowing the turn', exc_info=True)


def owner_key(request: Request) -> str:
    """Return the account owner, accounting for a JWT carried beside ingress auth."""

    from backend.wireup.core.auth import decode_access_token, user_token_from_request

    candidate = user_token_from_request(request)
    if candidate:
        try:
            payload = decode_access_token(candidate) or {}
            subject = payload.get('sub') or payload.get('user_id')
            if subject:
                return f'user:{subject}'
        except Exception:
            pass
    if request.scope.get('wireup.security', {}).get('production'):
        raise HTTPException(401, 'A valid signed-in user is required to access saved conversations.',
                            headers={'WWW-Authenticate': 'Bearer'})
    authorization = request.headers.get('authorization', '')
    token = authorization[len('Bearer '):] if authorization.startswith('Bearer ') else ''
    if token:
        return 'token:' + hashlib.sha256(token.encode()).hexdigest()[:16]
    return 'local'


@router.get('/threads', dependencies=[Depends(require_agent_access)])
async def threads(request: Request, limit: int = 40):
    saved = await agent_threads.list_threads(owner_key(request), limit)
    if saved is None:
        return {'threads': [], 'persisted': False,
                'warning': 'Conversations are not being saved: the database is unreachable.'}
    return {'threads': saved, 'persisted': True}


@router.post('/threads', dependencies=[Depends(require_agent_access)])
async def new_thread(request: Request, payload: NewSession | None = None):
    user_id = owner_key(request).removeprefix('user:') if owner_key(request).startswith('user:') else None
    project_id = (getattr(payload, 'project_id', None) or '').strip() or None if payload else None
    project_name = (getattr(payload, 'project_name', None) or '').strip() or None if payload else None
    if project_id:
        await _assert_project_owner(project_id, user_id)
    saved = await agent_threads.create_thread(owner_key(request), payload.title if payload else None,
                                             project_id=project_id, project_name=project_name)
    if saved is None:
        raise HTTPException(503, 'The database is unreachable, so a conversation cannot be saved. '
                                 'The agent chat needs it: history is the point.')
    return {'thread': saved}


@router.delete('/threads/{thread_id}', dependencies=[Depends(require_agent_access)])
async def remove_thread(thread_id: str, request: Request):
    if not await agent_threads.delete_thread(thread_id, owner_key(request)):
        raise HTTPException(404, 'That conversation is not saved on this account.')
    return {'ok': True}


@router.post('/threads/{thread_id}/abort', dependencies=[Depends(require_agent_access)])
async def thread_abort(thread_id: str, request: Request):
    """Stop a running turn: the saved conversation never holds the box session."""

    record = await agent_threads.require_thread(thread_id, owner_key(request))
    session_id = record['box_session_id']
    if not session_id:
        return {'ok': True, 'expired': True, 'result': None}
    try:
        result = await _request('POST', f'/api/session/{session_id}/interrupt')
    except HTTPException as error:
        if error.status_code != SESSION_GONE:
            raise
        return {'ok': True, 'expired': True, 'result': None}
    return {'ok': True, 'result': result}


@router.get('/threads/{thread_id}/messages', dependencies=[Depends(require_agent_access)])
async def thread_history(thread_id: str, request: Request):
    owner = owner_key(request)
    record = await agent_threads.require_thread(thread_id, owner)
    messages = await agent_threads.history(thread_id, owner)
    if messages is None:
        return {'thread_id': thread_id, 'messages': [], 'persisted': False,
                'box_session': bool(record['box_session_id'])}
    return {'thread_id': thread_id, 'messages': messages, 'persisted': True,
            'box_session': bool(record['box_session_id'])}


def _update_captured_part(captured: dict[str, Any], raw_part_id: str | None, updater) -> None:
    parts: dict[str, str] = captured.setdefault('text_parts', {})
    order: list[str] = captured.setdefault('part_order', [])
    key = raw_part_id or '__default__'
    if raw_part_id and raw_part_id not in parts and order == ['__default__'] and '__default__' in parts:
        parts[raw_part_id] = parts.pop('__default__')
        order[0] = raw_part_id
    if key not in parts:
        parts[key] = ''
        order.append(key)
    parts[key] = updater(parts[key])
    captured['text'] = '\n\n'.join(parts[k] for k in order if parts.get(k))


def _collect(event: dict, captured: dict[str, Any]) -> None:
    """Accumulate a turn so the saved transcript matches what the user saw."""

    kind = event.get('type')
    properties = event.get('properties') or {}
    if kind == 'message.part.delta' and isinstance(properties.get('delta'), str):
        field = properties.get('field')
        if field and field != 'text':
            return
        part_id = properties.get('partID') if isinstance(properties.get('partID'), str) else None
        delta = properties['delta']
        _update_captured_part(captured, part_id, lambda prev: prev + delta)
    elif kind == 'message.part.updated':
        part = properties.get('part') or {}
        if isinstance(part, dict) and part.get('type') == 'text' and isinstance(part.get('text'), str):
            text_val = part['text']
            if text_val.lstrip().startswith('[Active WireUp project_id:'):
                return
            part_id = part.get('id') if isinstance(part.get('id'), str) else None
            _update_captured_part(captured, part_id, lambda _prev: text_val)
        if isinstance(part, dict) and part.get('type') == 'tool':
            tool = agent_threads.summarise_tools([part])
            if tool:
                existing = {item['id']: index for index, item in enumerate(captured['tools'])}
                if tool[0]['id'] in existing:
                    captured['tools'][existing[tool[0]['id']]] = tool[0]
                else:
                    captured['tools'].append(tool[0])
    elif kind == 'message.updated':
        info = properties.get('info') or {}
        if isinstance(info, dict):
            if info.get('role') == 'user':
                return
            captured['model'] = info.get('modelID') or captured['model']
            # Meter the turn: OpenCode reports cost+tokens per assistant
            # message, and the Bedrock path reports Converse usage in the same
            # fields. `message.updated` repeats, so keep the latest per id.
            detail = usage_pricing.usage_from_opencode_info(info)
            if detail is not None:
                key = info.get('id') if isinstance(info.get('id'), str) else 'turn'
                captured.setdefault('usage_by_message', {})[key] = detail
                if detail.get('provider'):
                    captured['provider'] = detail['provider']
            reported = _extract_opencode_error(info.get('error'))
            if reported:
                captured['error'] = reported
    elif kind == 'session.error':
        reported = _extract_opencode_error(properties.get('error'))
        if reported:
            captured['error'] = reported
    elif kind in ('bridge.error', 'bridge.timeout'):
        captured['error'] = str(properties.get('message') or 'The agent bridge reported a problem.')


@router.post('/threads/{thread_id}/messages', dependencies=[Depends(require_agent_access)])
async def thread_prompt(thread_id: str, payload: Prompt, request: Request):
    """Prompt the agent in a saved conversation and store both turns."""

    owner = owner_key(request)
    record = await agent_threads.require_thread(thread_id, owner)
    user_id = owner.removeprefix('user:') if owner.startswith('user:') else None
    # The thread is the source of truth for the active project; a per-message
    # value only fills in a missing one and must agree with it.
    if not payload.project_id and getattr(record, 'project_id', None):
        payload.project_id = record['project_id']
        payload.project_name = payload.project_name or record.get('project_name')
    if payload.project_id:
        await _assert_project_owner(payload.project_id, user_id)
    if getattr(record, 'project_id', None) and payload.project_id and payload.project_id != record['project_id']:
        raise HTTPException(400, 'This conversation is bound to a different project.')
    # Paid models bill the deployment owner's AWS account, so the per-account
    # lifetime cap is checked before the turn starts, not after it is billed.
    await _enforce_budget(owner)
    # AWS Bedrock prompts go through OpenCode whenever a box is reachable,
    # including the local Electron box. Only the standalone Bedrock loop (which
    # has WireUp MCP tools but no native terminal/file tools) is used as a
    # fallback when no box is configured.
    bedrock_via_box = False
    if (payload.provider or '').strip().lower() == 'bedrock':
        if configured():
            bedrock_via_box = True
        else:
            return await _bedrock_thread_prompt(thread_id, payload, record)
    else:
        # Non-Bedrock provider (relay/auto): only available if agent box is configured
        if not _is_local_dev():
            _ensure_configured()

    logger.info(
        'agent turn: thread=%s provider=%s bedrock_via_box=%s model=%s project=%s',
        thread_id, payload.provider, bedrock_via_box, payload.model, payload.project_id,
    )

    clean_user_text = _clean_user_prompt(payload.text)
    opencode_text = _opencode_prompt_text(payload)
    body: dict[str, Any] = {'text': opencode_text}
    model_label = 'auto'
    if bedrock_via_box:
        model_id = bedrock_provider.resolve_model(payload.model)
        transport = bedrock_provider.transport_for_model(model_id)
        provider_id = 'wireup-bedrock-mantle' if transport == 'mantle' else 'wireup-bedrock'
        body['model'] = {'providerID': provider_id, 'id': model_id}
        model_label = model_id
    elif payload.model and payload.model != 'auto':
        body['model'] = {'providerID': _effective_provider_id(), 'id': payload.model}
        model_label = payload.model

    project_name = payload.project_name or await _resolve_project_name(payload.project_id, user_id)
    await agent_threads.append_message(thread_id, role='user', text=clean_user_text,
                                       title=agent_threads.title_from(clean_user_text),
                                       project_id=payload.project_id, project_name=project_name)

    initial_session_id: str | None = record['box_session_id']
    turn_ceiling = _turn_timeout()

    async def stream() -> AsyncIterator[str | bytes]:
        captured: dict[str, Any] = {'text': '', 'tools': [], 'model': model_label, 'error': None,
                                    'provider': None, 'usage_by_message': {}}
        # Latency accounting for the saved-thread path the UI actually uses.
        turn_started_at = time.monotonic()
        first_text_at: float | None = None
        wake_retries = 0
        box_stream_died = False
        user_message_ids: set[str] = set()
        assistant_message_ids: set[str] = set()
        direct_fallbacks = (
            list(DIRECT_FALLBACK_MODELS)
            if _last_relay_mode == 'direct' and (not payload.model or payload.model == 'auto')
            else []
        )
        free_limit_switches = 0
        failure_guard = RepeatFailureGuard()
        opencode_models: dict[str, dict] = {}
        target = initial_session_id
        started = False
        deadline = asyncio.get_event_loop().time() + turn_ceiling
        try:
            # Emit an immediate SSE comment so proxies (Render/Vercel) never hit a
            # TTFB timeout while a sleeping Free-tier agent box cold-starts (~35-55s).
            yield b': connecting\n\n'

            if not target:
                try:
                    target = await _open_session(agent_threads.title_from(clean_user_text), raise_auth=True)
                except HTTPException as auth_err:
                    frame = {'type': 'bridge.error', 'properties': {'message': str(auth_err.detail)}}
                    _collect(frame, captured)
                    yield _event_frame(frame)
                    return
                if not target:
                    frame = {'type': 'bridge.error', 'properties': {
                        'message': 'The agent box is still waking up from sleep and did not finish booting in time. Please send again in a few seconds.'}}
                    _collect(frame, captured)
                    yield _event_frame(frame)
                    return
                await agent_threads.set_box_session(thread_id, target)

            wake_deadline = time.monotonic() + _wake_timeout()
            wake_delay = 1.0
            while True:
                try:
                    async with _new_client(timeout=httpx.Timeout(30.0, read=turn_ceiling, write=30.0, pool=30.0)) as client:
                        async with client.stream('GET', '/api/event', headers={'accept': 'text/event-stream'}) as events:
                            if events.status_code in TRANSIENT_WAKE_STATUSES and time.monotonic() < wake_deadline:
                                wake_retries += 1
                                yield b': waking\n\n'
                                await asyncio.sleep(min(wake_delay, max(0.2, wake_deadline - time.monotonic())))
                                wake_delay = min(wake_delay * 1.6, 3.0)
                                continue
                            if events.status_code >= 400:
                                event_body = await _read_response_excerpt(events)
                                if is_cloudflare_challenge(events.status_code, events.headers, event_body) or events.status_code == 429:
                                    message = upstream_http_error('Agent box event stream', events.status_code, events.headers, event_body)
                                else:
                                    detail = event_body[:300].decode('utf-8', 'replace')
                                    message = f'The agent box refused the event stream (HTTP {events.status_code}): {detail}'
                                frame = {'type': 'bridge.error', 'properties': {'message': message}}
                                _collect(frame, captured)
                                yield _event_frame(frame)
                                return
                            await _ensure_mcp_connected(client)
                            sent = await _send_opencode_prompt(client, target, body)
                            attempts = 0
                            while sent.status_code == SESSION_GONE and attempts < 2:
                                attempts += 1
                                replacement = await _replace_lost_session(target, fresh=attempts > 1)
                                if not replacement:
                                    break
                                target = replacement
                                await agent_threads.set_box_session(thread_id, replacement)
                                frame = {'type': 'bridge.session_replaced', 'properties': {
                                    'threadID': thread_id,
                                    'sessionID': replacement,
                                    'replacedFrom': initial_session_id or target,
                                    'message': 'The agent box restarted and lost its copy of this session. '
                                               'The saved history is unaffected; this turn continues in a new one.',
                                }}
                                yield _event_frame(frame)
                                sent = await _send_opencode_prompt(client, target, body)
                            started = sent.status_code in (200, 202, 204)
                            if not started:
                                detail = (await sent.aread())[:400].decode('utf-8', 'replace')
                                frame = {'type': 'bridge.error', 'properties': {
                                    'message': f'The agent box rejected the prompt (HTTP {sent.status_code}): {detail}'}}
                                _collect(frame, captured)
                                yield _event_frame(frame)
                                return
                            yield _event_frame({'type': 'bridge.prompt_accepted', 'properties': {
                                'threadID': thread_id, 'sessionID': target, 'model': model_label}})

                            iterator = events.aiter_lines()
                            suppress_idle_once = False
                            while True:
                                if asyncio.get_event_loop().time() > deadline:
                                    frame = {'type': 'bridge.timeout', 'properties': {
                                        'message': f'The turn exceeded {int(turn_ceiling)}s; it keeps running on the box. '
                                                   'Reconnect or abort it.'}}
                                    _collect(frame, captured)
                                    yield _event_frame(frame)
                                    return
                                try:
                                    line = await asyncio.wait_for(iterator.__anext__(), timeout=HEARTBEAT_SECONDS)
                                except asyncio.TimeoutError:
                                    yield b': keep-alive\n\n'
                                    continue
                                except StopAsyncIteration:
                                    box_stream_died = True
                                    break
                                if not line.startswith('data: '):
                                    continue
                                try:
                                    event = json.loads(line[6:])
                                except ValueError:
                                    continue
                                if not isinstance(event, dict):
                                    continue
                                event = _normalize_opencode_event(event, opencode_models)
                                if not isinstance(event, dict):
                                    continue
                                kind = event.get('type')
                                if kind in ('server.heartbeat', 'server.connected'):
                                    continue
                                if not _relevant(event, target):
                                    continue
                                if _is_user_turn_echo(event, user_message_ids, assistant_message_ids, opencode_text):
                                    continue
                                # Time to first *visible* answer: a text delta (or
                                # a full text part on box versions that send those
                                # instead). Tool events and heartbeats do not count,
                                # so this measures the model/relay path rather than
                                # the SSE connection setup.
                                _timing_props = event.get('properties') or {}
                                _timing_part = _timing_props.get('part') if isinstance(_timing_props, dict) else None
                                _is_text = (
                                    (kind == 'message.part.delta'
                                     and (not _timing_props.get('field') or _timing_props.get('field') == 'text'))
                                    or (kind == 'message.part.updated'
                                        and isinstance(_timing_part, dict) and _timing_part.get('type') == 'text')
                                )
                                if _is_text and first_text_at is None:
                                    first_text_at = time.monotonic()
                                repeated = failure_guard.observe(event)
                                if repeated:
                                    # The same tool failure keeps repeating: stop the
                                    # turn and say so instead of letting it loop.
                                    logger.warning('aborting %s after repeated tool failure', target)
                                    try:
                                        await _interrupt_opencode_session(client, target)
                                    except httpx.HTTPError:
                                        pass
                                    yield _event_frame(event)
                                    frame = {'type': 'bridge.error', 'properties': {'message': repeated}}
                                    _collect(frame, captured)
                                    yield _event_frame(frame)
                                    return
                                if kind == 'session.status':
                                    fatal_err, reason = _terminal_retry_error(event)
                                    st_obj = (event.get('properties') or {}).get('status') or {}
                                    # A free-tier limit on the relay provider is
                                    # account-level (switching cannot help), but
                                    # in direct mode each free model has its own
                                    # bucket: an exhausted big-pickle must fail
                                    # over to the next free model, not die.
                                    free_tier_switchable = (
                                        reason == 'free_tier_limit'
                                        and _retry_provider(event) != 'wireup-relay'
                                        and free_limit_switches < MAX_FREE_LIMIT_SWITCHES
                                    )
                                    if (
                                        isinstance(st_obj, dict)
                                        and st_obj.get('type') == 'retry'
                                        and direct_fallbacks
                                        and (reason != 'free_tier_limit' or free_tier_switchable)
                                    ):
                                        next_model = direct_fallbacks.pop(0)
                                        if reason == 'free_tier_limit':
                                            free_limit_switches += 1
                                        logger.warning(
                                            'direct-mode thread retry on %s (%s); failing over to %s',
                                            target, st_obj.get('message'), next_model,
                                        )
                                        try:
                                            await _interrupt_opencode_session(client, target)
                                            retry_sent = await _send_opencode_prompt(
                                                client, target, body,
                                                model={'providerID': 'opencode', 'id': next_model},
                                            )
                                            if retry_sent.status_code in (200, 202, 204):
                                                suppress_idle_once = True
                                                captured['model'] = next_model
                                                yield _event_frame({
                                                    'type': 'session.status',
                                                    'properties': {
                                                        'sessionID': target,
                                                        'status': {
                                                            'type': 'retry',
                                                            'attempt': 1,
                                                            'message': f'Switching to {next_model}…',
                                                        },
                                                    },
                                                })
                                                continue
                                        except httpx.HTTPError:
                                            pass
                                    if fatal_err:
                                        try:
                                            await _interrupt_opencode_session(client, target)
                                        except httpx.HTTPError:
                                            pass
                                        yield _event_frame(event)
                                        err_frame = {'type': 'bridge.error', 'properties': {'message': fatal_err}}
                                        _collect(err_frame, captured)
                                        yield _event_frame(err_frame)
                                        return
                                if kind == 'session.idle' and suppress_idle_once:
                                    suppress_idle_once = False
                                    continue
                                if (
                                    kind == 'session.error' and direct_fallbacks
                                    and free_limit_switches < MAX_FREE_LIMIT_SWITCHES
                                    and _is_free_limit_event(event)
                                ):
                                    # Some box versions surface the free limit as a
                                    # terminal session.error instead of a retry
                                    # status. Same remedy in direct mode: resend
                                    # the prompt on the next free model.
                                    next_model = direct_fallbacks.pop(0)
                                    free_limit_switches += 1
                                    logger.warning(
                                        'direct-mode thread free-limit session error on %s; failing over to %s',
                                        target, next_model,
                                    )
                                    try:
                                        await _interrupt_opencode_session(client, target)
                                        retry_sent = await _send_opencode_prompt(
                                            client, target, body,
                                            model={'providerID': 'opencode', 'id': next_model},
                                        )
                                        if retry_sent.status_code in (200, 202, 204):
                                            suppress_idle_once = True
                                            captured['model'] = next_model
                                            captured['error'] = None
                                            yield _event_frame({
                                                'type': 'session.status',
                                                'properties': {
                                                    'sessionID': target,
                                                    'status': {
                                                        'type': 'retry',
                                                        'attempt': 1,
                                                        'message': f'Switching to {next_model}…',
                                                    },
                                                },
                                            })
                                            continue
                                    except httpx.HTTPError:
                                        pass
                                yield _event_frame(event)
                                _collect(event, captured)
                                if kind in ('session.idle', 'session.error'):
                                    return
                            if box_stream_died:
                                logger.warning(
                                    'agent box stream ended without session.idle/session.error: thread=%s text_len=%d error=%s',
                                    thread_id, len(captured['text'] or ''), bool(captured['error']),
                                )
                                if not captured['text'] and not captured['error']:
                                    frame = {'type': 'bridge.error', 'properties': {
                                        'message': (
                                            'The agent box did not return a response. '
                                                    'Bedrock turns routed through the agent box need '
                                                    'AWS_REGION + AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY '
                                                    'on the agent box (wireup-agent-box.onrender.com), '
                                                    'not just the main backend.')
                                    }}
                                    _collect(frame, captured)
                                    yield _event_frame(frame)
                                elif captured['text'] and not captured['error']:
                                    # OpenCode sometimes closes the SSE subscription
                                    # after the final text part but before its idle
                                    # event. The answer is already on the wire; close
                                    # the turn cleanly instead of painting it red.
                                    yield _event_frame({'type': 'session.idle', 'properties': {
                                        'sessionID': target,
                                    }})
                            break
                except httpx.HTTPError as error:
                    if not started and time.monotonic() < wake_deadline:
                        await _drop_client()
                        wake_retries += 1
                        yield b': waking\n\n'
                        await asyncio.sleep(min(wake_delay, max(0.2, wake_deadline - time.monotonic())))
                        wake_delay = min(wake_delay * 1.6, 3.0)
                        continue
                    raise
        except httpx.HTTPError as error:
            frame = {'type': 'bridge.error', 'properties': {
                'message': f'Lost the agent box connection: {error}'}}
            _collect(frame, captured)
            yield _event_frame(frame)
        finally:
            duration_ms = (time.monotonic() - turn_started_at) * 1000.0
            ttfb_ms = ((first_text_at - turn_started_at) * 1000.0
                       if first_text_at is not None else None)
            agent_latency.record_turn(
                thread_id=thread_id, duration_ms=duration_ms, ttfb_ms=ttfb_ms,
                tool_calls=len(captured['tools']), text_chars=len(captured['text'] or ''),
                error=captured['error'], cold_start=wake_retries > 0,
                provider=captured.get('provider'), model=captured['model'],
            )
            logger.info(
                'agent turn timing: thread=%s duration_ms=%.0f ttfb_ms=%s tools=%d '
                'text_chars=%d cold_start=%s error=%s',
                thread_id, duration_ms, 'none' if ttfb_ms is None else f'{ttfb_ms:.0f}',
                len(captured['tools']), len(captured['text'] or ''), wake_retries > 0,
                bool(captured['error']),
            )
            try:
                await agent_threads.append_message(
                    thread_id, role='assistant', text=captured['text'], model=captured['model'],
                    tools=captured['tools'], error=captured['error'],
                    provider=captured.get('provider') or 'opencode',
                    project_id=payload.project_id, project_name=project_name,
                    usage=usage_pricing.totals_from_messages(captured.get('usage_by_message') or {}),
                )
            except Exception as error:  # a dropped connection must not lose the turn
                logger.warning('could not save the assistant turn of %s: %s', thread_id, error)
            if not started:
                logger.warning('saved conversation %s never reached the box', thread_id)

    return StreamingResponse(stream(), media_type='text/event-stream', headers={
        'cache-control': 'no-cache',
        'connection': 'keep-alive',
        'x-accel-buffering': 'no',
    })


async def _assert_project_owner(project_id: str, user_id: str | None) -> None:
    """Check conversation project context before any agent/provider call starts."""
    if not user_id:
        if os.getenv('WIREUP_DEPLOYMENT', '').strip().lower() != 'production':
            return
        raise HTTPException(403, 'A signed-in account is required to attach a project to an agent conversation.')
    try:
        import uuid

        from sqlalchemy import select

        from backend.wireup.core.database import AsyncSessionLocal
        from backend.wireup.core.db_models import Project
        async with AsyncSessionLocal() as db:
            owned = (await db.execute(select(Project.id).where(
                Project.id == project_id, Project.user_id == uuid.UUID(user_id),
            ))).scalar_one_or_none()
        if owned is None:
            raise HTTPException(404, 'Project not found on this account.')
    except HTTPException:
        raise
    except Exception as error:
        logger.warning('could not verify agent project ownership for %s: %s', project_id, error)
        raise HTTPException(503, 'Project ownership could not be verified right now.') from error


async def _resolve_project_name(project_id: str | None, user_id: str | None = None) -> str | None:
    """Display name for usage attribution, scoped to the authenticated owner."""
    if not project_id or not user_id:
        return None
    try:
        import uuid

        from sqlalchemy import select

        from backend.wireup.core.database import AsyncSessionLocal
        from backend.wireup.core.db_models import Project
        async with AsyncSessionLocal() as db:
            return (await db.execute(select(Project.name).where(
                Project.id == project_id, Project.user_id == uuid.UUID(user_id),
            ))).scalar_one_or_none()
    except Exception:
        return None


@router.get('/bedrock/status', dependencies=[Depends(require_agent_access)])
async def bedrock_status() -> dict[str, Any]:
    """AWS Bedrock provider state + model catalog (also in /status)."""

    return bedrock_provider.status() | {
        'via': 'opencode' if configured() else 'standalone',
        'routed_via_box': configured(),
        'sendable': bedrock_provider.configured() or configured(),
    }


@router.get('/bedrock/debug', include_in_schema=False)
async def bedrock_debug_page():
    """Self-contained HTML debugger — works even when the deployed frontend is stale.

    No auth on the page itself (it contains no data); its JavaScript calls the
    authenticated JSON endpoint with the browser's token, so it reports on the
    process that actually answers the chat.
    """

    from fastapi.responses import HTMLResponse

    from backend.wireup.agent.bedrock_debug_page import debug_page

    return HTMLResponse(debug_page(), headers={'cache-control': 'no-store'})


@router.get('/bedrock/diagnostics', dependencies=[Depends(require_agent_access)])
async def bedrock_diagnostics(
    probe: bool = Query(default=False, description='Also run one real, minimal Bedrock call.'),
    model: str | None = Query(default=None, max_length=200),
    values: bool = Query(default=False, description='Show masked value shapes (never raw secrets).'),
) -> dict[str, Any]:
    """Heavy, secret-safe debugging for "the keys are set but it says unconfigured".

    Reports every supported variable name, the source it was found in (process
    env / env file / runtime file / AWS chain), whether the value needed
    cleaning, which deploy answered, and what boto3's own credential chain
    resolves to. `?probe=1` additionally makes one real 16-token call so config
    failures are separated from IAM/quota/model failures.
    """

    report = bedrock_provider.diagnostics(include_values=values)
    report['via'] = 'opencode' if configured() else 'standalone'
    report['opencode_box'] = {
        'configured': configured(),
        'base_url': _base_url() or None,
        # The box path needs its own AWS env; this backend cannot see it.
        'note': ('Bedrock turns are routed through the agent box, which needs its '
                 'own AWS_REGION + credentials. This report only covers the backend.'
                 if configured() else
                 'No agent box configured — Bedrock streams from this backend.'),
    }
    if probe:
        report['probe'] = await bedrock_provider.probe(model)
    logger.info('bedrock diagnostics: configured=%s region=%s auth=%s issues=%s',
                report.get('configured'), report.get('region'), report.get('auth'),
                [issue.get('code') for issue in report.get('issues') or []])
    return report


async def _bedrock_thread_prompt(thread_id: str, payload: Prompt, record: dict[str, Any]):
    """AWS Bedrock turn in a saved conversation.

    Fully separate from the OpenCode box: Converse streams from this backend
    and executes WireUp tools in-process. Same SSE frames, same thread saving
    (with exact per-turn token usage from Bedrock) as the box path.
    """

    clean_user_text = _clean_user_prompt(payload.text)
    model_id = bedrock_provider.resolve_model(payload.model)
    owner = str(record.get('owner') or '')
    # This is the one path that bills AWS directly from this service, so the
    # lifetime cap is re-checked here as well as at the call site: a future
    # caller must not be able to reach Bedrock without going through it.
    await _enforce_budget(owner)
    user_id = owner.removeprefix('user:') if owner.startswith('user:') else None
    if not payload.project_id and record.get('project_id'):
        payload.project_id = record['project_id']
        payload.project_name = payload.project_name or record.get('project_name')
    project_name = payload.project_name or await _resolve_project_name(payload.project_id, user_id)
    await agent_threads.append_message(
        thread_id, role='user', text=clean_user_text,
        title=agent_threads.title_from(clean_user_text),
        project_id=payload.project_id, project_name=project_name,
    )
    history = await agent_threads.history(thread_id, record['owner']) or []

    async def stream() -> AsyncIterator[str | bytes]:
        captured: dict[str, Any] = {'text': '', 'tools': [], 'model': model_id, 'error': None,
                                    'provider': bedrock_provider.PROVIDER_ID, 'usage_by_message': {}}
        try:
            yield b': connecting\n\n'
            yield _event_frame({'type': 'bridge.prompt_accepted', 'properties': {
                'threadID': thread_id, 'model': model_id, 'provider': bedrock_provider.PROVIDER_ID}})
            async for event in bedrock_provider.stream_turn(
                thread_id=thread_id, history=history, model=model_id,
                project_id=payload.project_id, project_name=project_name,
            ):
                _collect(event, captured)
                yield _event_frame(event)
        except Exception as error:
            logger.exception('bedrock standalone turn failed: thread=%s model=%s', thread_id, model_id)
            frame = {'type': 'bridge.error', 'properties': {'message': f'AWS Bedrock failed: {error}'}}
            _collect(frame, captured)
            yield _event_frame(frame)
        finally:
            try:
                await agent_threads.append_message(
                    thread_id, role='assistant', text=captured['text'], model=captured['model'],
                    tools=captured['tools'], error=captured['error'],
                    provider=bedrock_provider.PROVIDER_ID,
                    project_id=payload.project_id, project_name=project_name,
                    usage=usage_pricing.totals_from_messages(captured.get('usage_by_message') or {}),
                )
            except Exception as error:
                logger.warning('could not save the bedrock turn of %s: %s', thread_id, error)

    return StreamingResponse(stream(), media_type='text/event-stream', headers={
        'cache-control': 'no-cache',
        'connection': 'keep-alive',
        'x-accel-buffering': 'no',
    })


@router.get('/health', include_in_schema=False)
async def health():
    return JSONResponse({'configured': configured(), 'box_url': _base_url() or None})
