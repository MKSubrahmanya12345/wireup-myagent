"""AWS Bedrock as a standalone chat provider — separate from the OpenCode box.

Why Converse (not InvokeModel): for a multi-tenant system the Converse API is
the manageable surface — one request/response/tool-use shape for every model
(Claude, Kimi, Nova, DeepSeek...), native `toolConfig`, streaming over one
event format, and a `usage` block on every response (input/output/cache
tokens) which is exactly what per-prompt / per-chat / per-project metering
needs. InvokeModel would mean per-model payload dialects and per-model
stream parsers. Model choice becomes pure configuration
(`modelId` + region + credentials), and tenants can later be separated with
application inference profiles + cost-allocation tags without code changes.

The turn runs an agent loop: stream the model, execute WireUp tools
in-process through the same MCP dispatch the OpenCode path uses (one tool
runtime per chat thread), feed results back, repeat. Events are emitted in
the shape the chat frontend already renders, so transcripts, tool lines and
usage capture work identically across providers.

Environment:
  AWS_REGION (or BEDROCK_REGION / AWS_DEFAULT_REGION)
  AWS_BEARER_TOKEN_BEDROCK          Bedrock API key (simplest), or
  AWS_ACCESS_KEY_ID + AWS_SECRET_ACCESS_KEY (+ AWS_SESSION_TOKEN), or
  AWS_PROFILE / AWS_WEB_IDENTITY_TOKEN_FILE  (standard boto3 chain)
  BEDROCK_DEFAULT_MODEL             default modelId/profile (kimi-k2.5)
  BEDROCK_MAX_STEPS                 tool-loop ceiling per turn (default 12)
  BEDROCK_MAX_TOKENS                max output tokens per call (default 8192)
  BEDROCK_TRANSPORT                 optional override: converse | mantle
  BEDROCK_MANTLE_REASONING_EFFORT   GPT reasoning effort on Mantle (default low)

Most models run through the Converse API on `bedrock-runtime`. Models whose
catalog entry says `transport='mantle'` (the GPT-5.6 family) instead call the
OpenAI-compatible Chat Completions API on the `bedrock-mantle` endpoint,
which has independent per-model quotas. Both transports emit identical chat
events and usage, so the frontend and cost ledger cannot tell them apart.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
from collections.abc import AsyncIterator
from typing import Any

import backend.wireup.agent.bedrock_env as bedrock_env
from backend.wireup.core.logging_config import get_logger
from backend.wireup.agent.mcp_http import dispatch as tool_dispatch
from backend.wireup.agent.mcp_tools import INSTRUCTIONS, TOOL_DEFINITIONS
from backend.wireup.accounts.usage_pricing import usage_from_converse, usage_from_openai

logger = get_logger('wireup.bedrock')

PROVIDER_ID = 'amazon-bedrock'


def _tool_error_text(payload: Any) -> str | None:
    """The human-readable failure text of a WireUp tool dispatch payload."""

    if not isinstance(payload, dict):
        return None
    for key in ('error', 'message'):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:400]
    result = payload.get('result')
    if isinstance(result, dict):
        for key in ('error', 'message'):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:400]
    return None

# Models offered in the chat UI. `id` is the Bedrock modelId or
# inference-profile id; any other id can still be used via
# BEDROCK_DEFAULT_MODEL (it just won't appear in the dropdown).
MODELS: tuple[dict[str, Any], ...] = (
    {
        'id': 'moonshotai.kimi-k2.5', 'name': 'Kimi K2.5 (Moonshot)',
        'input': 0.60, 'output': 3.00, 'context': 262144,
        'notes': 'Budget coding agent — strong SWE-bench for ~1/3 the cost of Sonnet.',
        'regions': ('us-east-1', 'us-west-2', 'ap-south-1'),
    },
    {
        'id': 'global.anthropic.claude-sonnet-5', 'name': 'Claude Sonnet 5',
        'input': 2.00, 'output': 10.00, 'context': 1000000,
        'notes': 'Best tool-call reliability for long build/fix loops.',
    },
    {
        'id': 'openai.gpt-5.6-luna', 'name': 'GPT-5.6 Luna (Mantle)',
        'input': 0.22, 'output': 1.32, 'context': 1050000, 'transport': 'mantle',
        'notes': 'Cheapest GPT-5.6 tier on bedrock-mantle — separate quota from Kimi/runtime.',
        'regions': ('us-east-1', 'us-west-2'),
    },
    {
        'id': 'openai.gpt-5.6-terra', 'name': 'GPT-5.6 Terra (Mantle)',
        'input': 2.20, 'output': 13.20, 'context': 1050000, 'transport': 'mantle',
        'notes': 'Balanced GPT-5.6 tier on bedrock-mantle for harder agentic work.',
        'regions': ('us-east-1', 'us-west-2'),
    },
    {
        'id': 'openai.gpt-5.6-sol', 'name': 'GPT-5.6 Sol (Mantle)',
        'input': 4.40, 'output': 22.00, 'context': 1050000, 'transport': 'mantle',
        'notes': 'Strongest GPT-5.6 tier on bedrock-mantle; use when Luna/Terra quality is not enough.',
        'regions': ('us-east-1', 'us-west-2'),
    },
    {
        'id': 'amazon.nova-pro-v1:0', 'name': 'Amazon Nova Pro',
        'input': 0.80, 'output': 3.20, 'context': 300000,
        'notes': 'Balanced Amazon model, multimodal.',
    },
    {
        'id': 'amazon.nova-lite-v1:0', 'name': 'Amazon Nova Lite',
        'input': 0.06, 'output': 0.24, 'context': 300000,
        'notes': 'Cheapest capable option; simple questions and small edits.',
    },
)

MAX_HISTORY_MESSAGES = 40
MAX_TEXT_CHARS = 20000
TOOL_RESULT_CHARS = 20000


# --- configuration ---------------------------------------------------------
# All credential discovery lives in backend/bedrock_env.py: it understands
# every alias, reads env files / the runtime override, normalises pasted
# values, and explains exactly what is missing. These helpers are thin.
def _resolved() -> dict[str, Any]:
    return bedrock_env.resolve()


def region() -> str:
    return _resolved()['region']


def _auth_kind() -> str | None:
    return _resolved()['auth']


def configured() -> bool:
    return bool(_resolved()['configured'])


def unconfigured_reason() -> str | None:
    """Actionable one-liner: which variable is missing, and where to set it."""

    return _resolved()['reason']


def issues() -> list[dict[str, str]]:
    return _resolved()['issues']


def hints() -> list[str]:
    return bedrock_env.hints(_resolved())


def diagnostics(*, include_values: bool = False) -> dict[str, Any]:
    """Full redacted report — the source of truth for the debug panel."""

    report = bedrock_env.diagnostics(include_values=include_values)
    configured_now = report['configured']
    report.update({
        'provider': PROVIDER_ID,
        'default_transport': transport_for_model(default_model()),
        'models': list(MODELS),
        'via': 'backend-standalone',
        'region_advice': region_advice(),
        'max_steps': _max_steps(),
        'max_tokens': _max_tokens(),
    })
    if not configured_now:
        logger.warning('Bedrock diagnostics requested while unconfigured: %s',
                       report.get('reason'))
    return report


def default_model() -> str:
    return (os.getenv('BEDROCK_DEFAULT_MODEL') or '').strip() or MODELS[0]['id']


def resolve_model(requested: str | None) -> str:
    wanted = (requested or '').strip()
    return wanted if wanted and wanted != 'auto' else default_model()


def _model_entry(model_id: str) -> dict[str, Any] | None:
    return next((model for model in MODELS if model['id'] == model_id), None)


def transport_for_model(model_id: str) -> str:
    """Which Bedrock endpoint serves this model: 'converse' or 'mantle'."""

    override = (os.getenv('BEDROCK_TRANSPORT') or '').strip().lower()
    if override in {'converse', 'mantle'}:
        return override
    entry = _model_entry(model_id)
    if entry and entry.get('transport') in {'converse', 'mantle'}:
        return str(entry['transport'])
    # Bare `openai.gpt-*` ids are bedrock-mantle foundation-model ids; the
    # runtime ones always carry a `us.` / `global.` inference-profile prefix.
    if model_id.startswith('openai.gpt-'):
        return 'mantle'
    return 'converse'


def region_advice(model_id: str | None = None) -> str | None:
    """Warn when the configured region cannot serve the configured model.

    Model availability is regional, and a wrong region looks exactly like a
    credential problem ("403 / access denied") in the chat. The catalog only
    carries the regions this project has verified; models without a `regions`
    entry are assumed to be broadly available and are never flagged.
    """

    model = resolve_model(model_id)
    entry = _model_entry(model)
    current = region()
    if not entry or not current:
        return None
    allowed = entry.get('regions')
    if not allowed or current in allowed:
        return None
    transport = transport_for_model(model)
    extra = (
        ' Mantle models (openai.gpt-5.6-*) are region-limited and also need '
        'bedrock-mantle:CreateInference in that region.'
        if transport == 'mantle' else ''
    )
    return (f'{model} is not provisioned in {current} (verified regions: '
            f'{", ".join(allowed)}). A call from here usually fails with 403/'
            f'access-denied, which reads like a bad key.{extra} '
            'Set AWS_REGION to one of those regions, or pick a model that is '
            'available in ' + current + '.')


def status() -> dict[str, Any]:
    """Cheap provider state for the chat selector.

    Carries the *reason* it is unconfigured plus the concrete variable
    provenance, so the UI can say "AWS_REGION missing on this backend" instead
    of a bare "not configured" that contradicts the Render dashboard.
    """

    resolved = _resolved()
    return {
        'configured': resolved['configured'],
        'region': resolved['region'] or None,
        'auth': resolved['auth'],
        'default_model': default_model(),
        'models': list(MODELS),
        'api': 'converse',
        'transports': ['converse', 'mantle'],
        # Debug surface for the chat panel (never contains secret values).
        'reason': resolved['reason'],
        'issues': resolved['issues'],
        'notes': resolved['notes'],
        'hints': bedrock_env.hints(resolved)[:3],
        'sources': {
            'region': resolved['region_source'],
            'auth': resolved['auth_source'],
            'env_files': [item['path'] for item in resolved['env_files']],
            'runtime_file': resolved['runtime_file'],
        },
        'diagnostics_url': '/api/agent/bedrock/diagnostics',
        'runtime': bedrock_env.runtime_info(),
        # A key can be perfectly valid and still fail here: the model/region
        # pair is the other half of "it says my config is wrong".
        'credential_shape_suspicious': resolved.get('credential_shape_suspicious', False),
        'region_advice': region_advice(),
        'service': bedrock_env.service_label(),
    }


def _max_steps() -> int:
    # Hard ceiling: a typo like BEDROCK_MAX_STEPS=10000 turns one prompt into
    # thousands of paid tool steps. 100 is far beyond any real build loop.
    try:
        return min(100, max(1, int(os.getenv('BEDROCK_MAX_STEPS', '12'))))
    except ValueError:
        return 12


def _max_tokens() -> int:
    try:
        return max(256, int(os.getenv('BEDROCK_MAX_TOKENS', '8192')))
    except ValueError:
        return 8192


# --- boto3 client (lazy; tests monkeypatch _new_client) --------------------
_clients: dict[str, Any] = {}


def _new_client(region_name: str, **kwargs: Any):
    import boto3  # lazy: the backend must boot (and test) without AWS present

    return boto3.client('bedrock-runtime', **{'region_name': region_name, **kwargs})


def _client():
    # Resolve + normalise first: boto3 reads os.environ, so an alias
    # (`BEDROCK_SECRET_ACCESS_KEY`) or a quote-wrapped value has to be written
    # back under its canonical name, and the explicit kwargs pin the credentials
    # we actually validated (a stale chain inside boto3 must not win).
    resolved = bedrock_env.resolve()
    bedrock_env.apply_to_environ(resolved)
    name = resolved['region']
    cache_key = bedrock_env.credentials_fingerprint(resolved)
    if cache_key not in _clients:
        logger.info('creating bedrock-runtime client: region=%s auth=%s source=%s',
                    name, resolved['auth'], resolved['auth_source'])
        extra = bedrock_env.boto3_kwargs(resolved)
        extra.pop('region_name', None)  # passed positionally to _new_client
        _clients[cache_key] = _new_client(name, **extra)
    return _clients[cache_key]


# --- request building --------------------------------------------------------
def _tool_schema(definition: dict[str, Any]) -> dict[str, Any]:
    schema = definition.get('inputSchema') or {'type': 'object'}
    if not isinstance(schema, dict) or schema.get('type') != 'object':
        schema = {'type': 'object', 'properties': {}}
    return schema


def tool_config() -> dict[str, Any]:
    tools = []
    for definition in TOOL_DEFINITIONS:
        tools.append({'toolSpec': {
            'name': definition['name'],
            'description': (definition.get('description') or definition['name'])[:1024],
            'inputSchema': {'json': _tool_schema(definition)},
        }})
    return {'tools': tools}


def openai_tools() -> list[dict[str, Any]]:
    """WireUp MCP tools in OpenAI Chat Completions function-tool shape."""

    return [{'type': 'function', 'function': {
        'name': definition['name'],
        'description': (definition.get('description') or definition['name'])[:1024],
        'parameters': _tool_schema(definition),
        'strict': False,
    }} for definition in TOOL_DEFINITIONS]


def build_messages(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Saved transcript -> Converse messages (alternating, text only)."""

    messages: list[dict[str, Any]] = []
    for item in history or []:
        role = 'user' if item.get('role') == 'user' else 'assistant'
        text = (item.get('text') or '').strip()[:MAX_TEXT_CHARS]
        if not text:
            continue
        if messages and messages[-1]['role'] == role:
            messages[-1]['content'][0]['text'] += '\n\n' + text
        else:
            messages.append({'role': role, 'content': [{'text': text}]})
    while messages and messages[0]['role'] != 'user':
        messages.pop(0)
    return messages[-MAX_HISTORY_MESSAGES:]


def build_openai_messages(
    history: list[dict[str, Any]], system_text: str,
) -> list[dict[str, Any]]:
    """Saved transcript -> Chat Completions messages (system first)."""

    messages: list[dict[str, Any]] = [{'role': 'system', 'content': system_text}]
    for message in build_messages(history):
        text = ''.join(block.get('text', '') for block in message['content'])
        if text:
            messages.append({'role': message['role'], 'content': text})
    return messages


def _system_prompt(project_id: str | None, project_name: str | None) -> str:
    lines = [
        'You are the WireUp agent, running on AWS Bedrock. You build real Arduino '
        'hardware projects through the provided tools — never invent tool results, '
        'and verify work with the compile/test tools before claiming success.',
    ]
    if project_id:
        label = f' ("{project_name}")' if project_name else ''
        lines.append(
            f'Active WireUp project_id: {project_id}{label}. '
            'Use `select_project` if a tool reports no project is selected.'
        )
    lines.append(INSTRUCTIONS)
    return '\n\n'.join(lines)


# --- streaming bridge (boto3 sync stream -> async events) --------------------
class _StreamError:
    def __init__(self, error: Exception):
        self.error = error


async def _converse_stream_events(client: Any, kwargs: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[Any] = asyncio.Queue()

    def produce() -> None:
        try:
            response = client.converse_stream(**kwargs)
            for event in response.get('stream', []):
                loop.call_soon_threadsafe(queue.put_nowait, event)
        except Exception as error:  # surfaced to the async consumer below
            loop.call_soon_threadsafe(queue.put_nowait, _StreamError(error))
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    threading.Thread(target=produce, daemon=True).start()
    while True:
        item = await queue.get()
        if item is None:
            return
        if isinstance(item, _StreamError):
            raise item.error
        if isinstance(item, dict):
            yield item


def error_detail(error: Exception) -> dict[str, Any]:
    """The machine-readable half of an AWS error: code, HTTP status, request id.

    Botocore puts these on `error.response`; the chat/debug panel shows them so
    an operator can hand AWS Support the exact request id instead of a snippet
    of a Python string.
    """

    detail: dict[str, Any] = {}
    response = getattr(error, 'response', None)
    if isinstance(response, dict):
        error_block = response.get('Error') if isinstance(response.get('Error'), dict) else {}
        metadata = response.get('ResponseMetadata') if isinstance(response.get('ResponseMetadata'), dict) else {}
        if error_block.get('Code'):
            detail['error_code'] = str(error_block['Code'])
        if error_block.get('Message'):
            detail['error_message'] = str(error_block['Message'])
        if metadata.get('HTTPStatusCode'):
            detail['http_status'] = int(metadata['HTTPStatusCode'])
        if metadata.get('RequestId'):
            detail['request_id'] = str(metadata['RequestId'])
    detail.setdefault('error_type', type(error).__name__)
    text = str(error)
    detail.setdefault('raw_error', text[:1000])
    # bedrock-mantle raises plain RuntimeError('bedrock-mantle HTTP 403: {...}')
    match = re.search(r'bedrock-mantle HTTP (\d{3})', text)
    if match and 'http_status' not in detail:
        detail['http_status'] = int(match.group(1))
    match = re.search(r'"requestId"\s*:\s*"([^"]+)"', text)
    if match and 'request_id' not in detail:
        detail['request_id'] = match.group(1)
    return detail


def _error_hint(error: Exception) -> str:
    text = str(error)
    lowered = text.lower()
    if 'invalidclienttokenid' in lowered or 'unrecognizedclientexception' in lowered or 'invalidaccesskeyid' in lowered:
        return (
            f'AWS rejected the credentials: {text}. AWS says this access key id does not '
            'exist (or is inactive) in this account. If the key is valid elsewhere, check '
            'that the deploy is using THIS account and that AWS_REGION matches it.'
        )
    if 'signaturedoesnotmatch' in lowered:
        return (
            f'AWS rejected the request signature: {text}. The secret access key is '
            'wrong for this access key id (usually a truncated/edited paste). '
            'Re-copy AWS_SECRET_ACCESS_KEY and redeploy.'
        )
    if 'expiredtoken' in lowered or 'expired token' in lowered:
        return f'The temporary AWS credentials expired: {text}. Refresh AWS_SESSION_TOKEN (or use a long-lived key).'
    if 'invalidclienttokenid' in lowered or 'credential' in lowered and 'not found' in lowered:
        return f'AWS could not use the credentials: {text}.'
    if 'bedrock-mantle' in lowered and ('403' in lowered or 'accessdenied' in lowered or 'not authorized' in lowered):
        return (
            f'Bedrock Mantle refused the call: {text}. Either this Mantle model is not '
            f'provisioned in {region()} (they are region-limited — us-east-1 and '
            'us-west-2 are verified here), or the IAM principal lacks '
            'bedrock-mantle:CreateInference.'
        )
    if 'bedrock-mantle' in lowered and ('createinference' in lowered or 'not authorized' in lowered):
        return (
            f'Bedrock Mantle refused the call: {text}. Add '
            'bedrock-mantle:CreateInference to the backend IAM policy '
            '(resource arn:aws:bedrock-mantle:<region>:<account>:project/default or *).'
        )
    if 'accessdenied' in lowered or 'not authorized' in lowered or 'no such' in lowered and 'model' in lowered:
        return (
            f'Bedrock refused the call: {text}. Check IAM permissions '
            '(bedrock:InvokeModel + bedrock:InvokeModelWithResponseStream for '
            'Converse models, bedrock-mantle:CreateInference for Mantle models) '
            'and complete the model\'s first-time activation once from the '
            'Bedrock playground with an admin identity if it asks for agreements.'
        )
    if 'validationexception' in lowered and 'model' in lowered:
        return f'Bedrock rejected the model id: {text}. Set a valid BEDROCK_DEFAULT_MODEL / model id for {region()}.'
    if 'throttling' in lowered or 'http 429' in lowered or 'rate limit' in lowered or 'too many tokens' in lowered:
        return f'Bedrock throttled the account: {text}. Check this model\'s Service Quotas value in this region or retry shortly.'
    return f'Bedrock call failed: {text}'


def _bridge_error(message: str, *, detail: dict[str, Any] | None = None) -> dict[str, Any]:
    properties: dict[str, Any] = {'message': message}
    if detail:
        # Surfaced by the chat's error card: AWS error code, HTTP status and
        # request id, so the operator does not have to ssh into the logs.
        properties['detail'] = detail
    return {'type': 'bridge.error', 'properties': properties}


# --- bedrock-mantle transport (OpenAI-compatible Chat Completions) ------------
_sessions: dict[str, Any] = {}


def _boto_session():
    import boto3  # lazy, same as _new_client

    resolved = bedrock_env.resolve()
    bedrock_env.apply_to_environ(resolved)
    cache_key = bedrock_env.credentials_fingerprint(resolved)
    if cache_key not in _sessions:
        _sessions[cache_key] = boto3.Session(**bedrock_env.boto3_kwargs(resolved))
    return _sessions[cache_key]


def _mantle_base_path(model_id: str) -> str:
    override = (os.getenv('BEDROCK_MANTLE_BASE_PATH') or '').strip()
    if override:
        return '/' + override.strip('/')
    # OpenAI GPT models are served under /openai/v1; most other Mantle
    # models (Kimi, ...) live directly under /v1.
    if model_id.startswith('openai.') or '.openai.gpt-' in model_id:
        return '/openai/v1'
    return '/v1'


def _mantle_chat_url(model_id: str) -> str:
    return (
        f'https://bedrock-mantle.{region()}.api.aws'
        f'{_mantle_base_path(model_id)}/chat/completions'
    )


def _mantle_headers(body: bytes, url: str) -> dict[str, str]:
    """SigV4-sign a Mantle request; bearer token only as a last resort.

    Organizations may SCP-deny `*:CallWithBearerToken`, so real IAM
    credentials (the standard boto3 chain) always win when available.
    """

    try:
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest

        credentials = _boto_session().get_credentials()
    except Exception:
        credentials = None
    if credentials is not None:
        request = AWSRequest(
            method='POST', url=url, data=body,
            headers={'Content-Type': 'application/json'},
        )
        SigV4Auth(
            credentials.get_frozen_credentials(), 'bedrock-mantle', region(),
        ).add_auth(request)
        return dict(request.headers.items())
    token = (_resolved()['bearer'] or '').strip()
    if token:
        return {'Content-Type': 'application/json', 'Authorization': f'Bearer {token}'}
    raise RuntimeError('No AWS credentials available to sign the bedrock-mantle request')


async def _mantle_stream_lines(
    payload: dict[str, Any], *, model_id: str,
) -> AsyncIterator[str]:
    """POST one Chat Completions request and yield raw SSE lines."""

    import httpx  # backend dependency; lazy so provider import stays cheap

    body = json.dumps(payload, separators=(',', ':')).encode()
    url = _mantle_chat_url(model_id)
    headers = _mantle_headers(body, url)
    timeout = httpx.Timeout(30.0, read=900.0, write=30.0, pool=30.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream('POST', url, content=body, headers=headers) as response:
            if response.status_code >= 400:
                detail = (await response.aread()).decode('utf-8', 'replace')[:2000]
                raise RuntimeError(f'bedrock-mantle HTTP {response.status_code}: {detail}')
            async for line in response.aiter_lines():
                yield line


def _mantle_payload(
    model_id: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        'model': model_id,
        'messages': messages,
        'tools': tools,
        'tool_choice': 'auto',
        'stream': True,
        'stream_options': {'include_usage': True},
    }
    if model_id.startswith('openai.') or '.openai.gpt-' in model_id:
        # GPT-5.x reasoning models: `max_completion_tokens`, no temperature.
        payload['max_completion_tokens'] = _max_tokens()
        effort = (os.getenv('BEDROCK_MANTLE_REASONING_EFFORT') or 'low').strip().lower()
        if effort and effort != 'default':
            payload['reasoning_effort'] = effort
    else:
        payload['max_tokens'] = _max_tokens()
        payload['temperature'] = 0.2
    return payload


async def _stream_turn_mantle(
    *,
    thread_id: str,
    history: list[dict[str, Any]],
    model_id: str,
    project_id: str | None = None,
    project_name: str | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """One Mantle Chat Completions turn, emitting the same events as Converse."""

    session_id = f'bedrock:{thread_id}'
    if project_id:
        try:
            await tool_dispatch('select_project', {'project_id': project_id}, session_id)
        except Exception as error:
            logger.warning('bedrock pre-select of project %s failed: %s', project_id, error)

    messages = build_openai_messages(history, _system_prompt(project_id, project_name))
    if len(messages) <= 1:
        yield _bridge_error('Nothing to send: the conversation is empty.')
        return

    tools = openai_tools()
    max_steps = _max_steps()
    last_failed_key: tuple[str, str] | None = None
    repeat_failures = 0
    logger.info(
        'bedrock mantle turn start: thread=%s model=%s project=%s max_steps=%d',
        thread_id, model_id, project_id, max_steps,
    )

    for step in range(max_steps):
        msg_id = f'mantle-{thread_id[:8]}-s{step}'
        yield {'type': 'message.updated', 'properties': {'info': {
            'id': msg_id, 'role': 'assistant', 'modelID': model_id, 'providerID': PROVIDER_ID,
        }}}

        text = ''
        calls_by_index: dict[int, dict[str, Any]] = {}
        usage_in: dict[str, Any] | None = None

        def _finalise_inflight(message_id: str) -> AsyncIterator[dict[str, Any]]:
            """Close tool parts that were announced `running` but never dispatched."""

            for entry in calls_by_index.values():
                if entry.get('announced') and not entry.get('finalised'):
                    entry['finalised'] = True
                    yield {'type': 'message.part.updated', 'properties': {
                        'messageID': message_id,
                        'part': {
                            'id': entry['id'], 'messageID': message_id, 'type': 'tool',
                            'tool': entry['name'],
                            'state': {'status': 'error', 'title': entry['name'],
                                      'error': 'Interrupted before the tool finished.'},
                        },
                    }}
        try:
            async for line in _mantle_stream_lines(
                _mantle_payload(model_id, messages, tools), model_id=model_id,
            ):
                if not line.startswith('data:'):
                    continue
                data = line[5:].strip()
                if data == '[DONE]':
                    break
                try:
                    chunk = json.loads(data)
                except ValueError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                if chunk.get('error'):
                    raise RuntimeError(json.dumps(chunk['error'], default=str))
                if isinstance(chunk.get('usage'), dict):
                    usage_in = chunk['usage']
                choices = chunk.get('choices') or []
                if not choices or not isinstance(choices[0], dict):
                    continue
                delta = choices[0].get('delta') or {}
                content = delta.get('content')
                if isinstance(content, str) and content:
                    text += content
                    yield {'type': 'message.part.delta', 'properties': {
                        'messageID': msg_id, 'partID': f'{msg_id}-p0',
                        'field': 'text', 'delta': content,
                    }}
                reasoning = delta.get('reasoning_content') or delta.get('reasoning')
                if isinstance(reasoning, str) and reasoning:
                    yield {'type': 'message.part.delta', 'properties': {
                        'messageID': msg_id, 'partID': f'{msg_id}-r0',
                        'field': 'reasoning', 'delta': reasoning,
                    }}
                for tool_delta in delta.get('tool_calls') or []:
                    if not isinstance(tool_delta, dict):
                        continue
                    index = int(tool_delta.get('index') or 0)
                    entry = calls_by_index.setdefault(index, {
                        'id': f'{msg_id}-t{index}', 'name': 'tool',
                        'arguments': '', 'announced': False,
                    })
                    if tool_delta.get('id'):
                        entry['id'] = str(tool_delta['id'])
                    function = tool_delta.get('function') or {}
                    if function.get('name'):
                        entry['name'] = str(function['name'])
                    if isinstance(function.get('arguments'), str):
                        entry['arguments'] += function['arguments']
                    if not entry['announced']:
                        entry['announced'] = True
                        yield {'type': 'message.part.updated', 'properties': {
                            'messageID': msg_id,
                            'part': {
                                'id': entry['id'], 'messageID': msg_id, 'type': 'tool',
                                'tool': entry['name'], 'state': {'status': 'running'},
                            },
                        }}
        except Exception as error:
            for event in _finalise_inflight(msg_id):
                yield event
            detail = error_detail(error)
            logger.warning('bedrock converse stream failed for thread %s: %s',
                           thread_id, detail)
            yield _bridge_error(_error_hint(error), detail=detail)
            return

        tool_calls: list[dict[str, Any]] = []
        for index in sorted(calls_by_index):
            entry = calls_by_index[index]
            raw = entry['arguments']
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except ValueError:
                parsed = {}
            tool_calls.append({
                'id': entry['id'], 'name': entry['name'], 'raw': raw,
                'input': parsed if isinstance(parsed, dict) else {},
            })

        turn_usage = usage_from_openai(usage_in, model=model_id)
        yield {'type': 'message.updated', 'properties': {'info': {
            'id': msg_id, 'role': 'assistant', 'modelID': model_id, 'providerID': PROVIDER_ID,
            'cost': turn_usage.get('cost_usd') or 0,
            'tokens': {
                'input': turn_usage['input_tokens'], 'output': turn_usage['output_tokens'],
                'reasoning': turn_usage['reasoning_tokens'],
                'cache': {'read': turn_usage['cache_read_tokens'], 'write': turn_usage['cache_write_tokens']},
            },
            'time': {'completed': 1},
        }}}

        logger.info(
            'bedrock mantle step %d done: thread=%s model=%s tool_calls=%d',
            step, thread_id, model_id, len(tool_calls),
        )

        if not tool_calls:
            break
        if step == max_steps - 1:
            for event in _finalise_inflight(msg_id):
                yield event
            yield _bridge_error(f'Stopped after {max_steps} tool steps for this turn (BEDROCK_MAX_STEPS).')
            return

        messages.append({
            'role': 'assistant',
            'content': text or None,
            'tool_calls': [{'id': call['id'], 'type': 'function', 'function': {
                'name': call['name'], 'arguments': call['raw'],
            }} for call in tool_calls],
        })
        for call in tool_calls:
            payload = await tool_dispatch(call['name'], call['input'], session_id)
            ok = bool(payload.get('ok', True))
            logger.info('bedrock mantle tool %s: thread=%s ok=%s input=%s output=%s', call['name'], thread_id, ok,
                        str(call.get('input'))[:200], str(payload)[:200])
            fail_key = (call['name'], json.dumps(call.get('input') or {}, sort_keys=True, default=str))
            if not ok:
                repeat_failures = repeat_failures + 1 if fail_key == last_failed_key else 1
                last_failed_key = fail_key
                if repeat_failures >= 2:
                    for event in _finalise_inflight(msg_id):
                        yield event
                    yield _bridge_error(f"Stopped: {call['name']} failed twice with identical arguments. Provide the missing arguments or use a coding-capable agent.")
                    return
            else:
                last_failed_key, repeat_failures = None, 0
            entry = next((e for e in calls_by_index.values() if e['id'] == call['id']), None)
            if entry is not None:
                entry['finalised'] = True
            state: dict[str, Any] = {
                'status': 'completed' if ok else 'error',
                'title': call['name'],
                'input': call.get('input') if call.get('input') else None,
                'output': payload if ok else None,
            }
            if not ok:
                state['error'] = _tool_error_text(payload) or 'Tool failed.'
            yield {'type': 'message.part.updated', 'properties': {
                'messageID': msg_id,
                'part': {
                    'id': call['id'], 'messageID': msg_id, 'type': 'tool', 'tool': call['name'],
                    'state': state,
                },
            }}
            messages.append({
                'role': 'tool',
                'tool_call_id': call['id'],
                'content': json.dumps(payload, default=str)[:TOOL_RESULT_CHARS],
            })

    yield {'type': 'session.idle', 'properties': {'sessionID': session_id}}


# --- one streamed turn --------------------------------------------------------
async def stream_turn(
    *,
    thread_id: str,
    history: list[dict[str, Any]],
    model: str | None = None,
    project_id: str | None = None,
    project_name: str | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Yield chat events for one Bedrock turn (frontend/OpenCode-shaped)."""

    model_id = resolve_model(model)
    resolved = _resolved()
    logger.info(
        'bedrock turn start: thread=%s model=%s transport=%s project=%s configured=%s auth=%s region=%s',
        thread_id, model_id, transport_for_model(model_id), project_id,
        resolved['configured'], resolved['auth'], resolved['region'],
    )
    if not resolved['configured']:
        # Log the full provenance server-side (Render logs) and give the user a
        # message that names the *actual* missing variable, not a generic one.
        logger.warning('bedrock turn refused for thread %s: %s | %s',
                       thread_id, resolved['reason'], bedrock_env.startup_banner())
        detail = '; '.join(issue['message'] for issue in resolved['issues'][:3])
        yield _bridge_error(
            'AWS Bedrock is not configured on this backend. '
            + (resolved['reason'] or 'Missing region and credentials.')
            + (f' Details: {detail}' if detail else '')
            + ' Open the Bedrock debug panel in the chat (or GET '
              '/api/agent/bedrock/diagnostics) for the exact variable and source. '
              'Set AWS_REGION + AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY '
              '(or AWS_BEARER_TOKEN_BEDROCK) on the wireup-backend service, then redeploy.'
        )
        return
    if transport_for_model(model_id) == 'mantle':
        async for event in _stream_turn_mantle(
            thread_id=thread_id, history=history, model_id=model_id,
            project_id=project_id, project_name=project_name,
        ):
            yield event
        return
    try:
        client = _client()
    except Exception as error:
        yield _bridge_error(f'Could not create a Bedrock client: {error}')
        return

    session_id = f'bedrock:{thread_id}'
    if project_id:
        try:
            await tool_dispatch('select_project', {'project_id': project_id}, session_id)
        except Exception as error:  # the model can still call select_project itself
            logger.warning('bedrock pre-select of project %s failed: %s', project_id, error)

    messages = build_messages(history)
    if not messages:
        yield _bridge_error('Nothing to send: the conversation is empty.')
        return

    system = [{'text': _system_prompt(project_id, project_name)}]
    tools = tool_config()
    max_steps = _max_steps()
    last_failed_key: tuple[str, str] | None = None
    repeat_failures = 0

    for step in range(max_steps):
        msg_id = f'bedrock-{thread_id[:8]}-s{step}'
        yield {'type': 'message.updated', 'properties': {'info': {
            'id': msg_id, 'role': 'assistant', 'modelID': model_id, 'providerID': PROVIDER_ID,
        }}}

        kwargs = {
            'modelId': model_id,
            'messages': messages,
            'system': system,
            'toolConfig': tools,
            'inferenceConfig': {'maxTokens': _max_tokens(), 'temperature': 0.2},
        }

        content_blocks: dict[int, dict[str, Any]] = {}
        tool_inputs: dict[int, str] = {}
        finalised_tools: set[str] = set()
        stop_reason = 'end_turn'
        usage: dict[str, Any] | None = None

        def _finalise_inflight(message_id: str) -> AsyncIterator[dict[str, Any]]:
            """Close tool parts that were announced `running` but never dispatched."""

            for entry in content_blocks.values():
                tool_use = entry.get('toolUse') if isinstance(entry, dict) else None
                if tool_use and tool_use['toolUseId'] not in finalised_tools:
                    finalised_tools.add(tool_use['toolUseId'])
                    yield {'type': 'message.part.updated', 'properties': {
                        'messageID': message_id,
                        'part': {
                            'id': tool_use['toolUseId'], 'messageID': message_id, 'type': 'tool',
                            'tool': tool_use['name'],
                            'state': {'status': 'error', 'title': tool_use['name'],
                                      'error': 'Interrupted before the tool finished.'},
                        },
                    }}
        try:
            async for event in _converse_stream_events(client, kwargs):
                if 'contentBlockStart' in event:
                    block = event['contentBlockStart']
                    index = int(block.get('contentBlockIndex') or 0)
                    start = block.get('start') or {}
                    tool_use = start.get('toolUse')
                    if tool_use:
                        content_blocks[index] = {'toolUse': {
                            'toolUseId': tool_use.get('toolUseId') or f'{msg_id}-t{index}',
                            'name': tool_use.get('name') or 'tool', 'input': {},
                        }}
                        tool_inputs[index] = ''
                        yield {'type': 'message.part.updated', 'properties': {
                            'messageID': msg_id,
                            'part': {
                                'id': content_blocks[index]['toolUse']['toolUseId'],
                                'messageID': msg_id, 'type': 'tool',
                                'tool': content_blocks[index]['toolUse']['name'],
                                'state': {'status': 'running'},
                            },
                        }}
                elif 'contentBlockDelta' in event:
                    block = event['contentBlockDelta']
                    index = int(block.get('contentBlockIndex') or 0)
                    delta = block.get('delta') or {}
                    if isinstance(delta.get('text'), str) and delta['text']:
                        block_entry = content_blocks.setdefault(index, {'text': ''})
                        block_entry['text'] = block_entry.get('text', '') + delta['text']
                        yield {'type': 'message.part.delta', 'properties': {
                            'messageID': msg_id, 'partID': f'{msg_id}-p{index}',
                            'field': 'text', 'delta': delta['text'],
                        }}
                    reasoning = delta.get('reasoningContent') or {}
                    if isinstance(reasoning.get('text'), str) and reasoning['text']:
                        yield {'type': 'message.part.delta', 'properties': {
                            'messageID': msg_id, 'partID': f'{msg_id}-r{index}',
                            'field': 'reasoning', 'delta': reasoning['text'],
                        }}
                    tool_delta = delta.get('toolUse') or {}
                    if isinstance(tool_delta.get('input'), str):
                        tool_inputs[index] = tool_inputs.get(index, '') + tool_delta['input']
                elif 'messageStop' in event:
                    stop_reason = str(event['messageStop'].get('stopReason') or stop_reason)
                elif 'metadata' in event:
                    usage = event['metadata'].get('usage')
        except Exception as error:
            for event in _finalise_inflight(msg_id):
                yield event
            detail = error_detail(error)
            logger.warning('bedrock converse stream failed for thread %s: %s',
                           thread_id, detail)
            yield _bridge_error(_error_hint(error), detail=detail)
            return

        assistant_content: list[dict[str, Any]] = []
        tool_calls: list[dict[str, Any]] = []
        for index in sorted(content_blocks):
            entry = content_blocks[index]
            if 'text' in entry:
                if entry['text']:
                    assistant_content.append({'text': entry['text']})
            elif 'toolUse' in entry:
                raw_input = tool_inputs.get(index, '')
                try:
                    parsed = json.loads(raw_input) if raw_input.strip() else {}
                except ValueError:
                    parsed = {}
                entry['toolUse']['input'] = parsed if isinstance(parsed, dict) else {}
                assistant_content.append(entry)
                tool_calls.append(entry['toolUse'])

        turn_usage = usage_from_converse(usage, model=model_id)
        yield {'type': 'message.updated', 'properties': {'info': {
            'id': msg_id, 'role': 'assistant', 'modelID': model_id, 'providerID': PROVIDER_ID,
            'cost': turn_usage.get('cost_usd') or 0,
            'tokens': {
                'input': turn_usage['input_tokens'], 'output': turn_usage['output_tokens'],
                'reasoning': turn_usage['reasoning_tokens'],
                'cache': {'read': turn_usage['cache_read_tokens'], 'write': turn_usage['cache_write_tokens']},
            },
            'time': {'completed': 1},
        }}}

        logger.info(
            'bedrock step %d done: thread=%s model=%s stop_reason=%s tool_calls=%d input_tokens=%s output_tokens=%s cost_usd=%s',
            step, thread_id, model_id, stop_reason, len(tool_calls),
            turn_usage.get('input_tokens'), turn_usage.get('output_tokens'), turn_usage.get('cost_usd'),
        )

        if stop_reason != 'tool_use' or not tool_calls:
            break
        if step == max_steps - 1:
            for event in _finalise_inflight(msg_id):
                yield event
            yield _bridge_error(f'Stopped after {max_steps} tool steps for this turn (BEDROCK_MAX_STEPS).')
            return

        messages.append({'role': 'assistant', 'content': assistant_content})
        results: list[dict[str, Any]] = []
        for call in tool_calls:
            name = call['name']
            args = call.get('input') if isinstance(call.get('input'), dict) else {}
            payload = await tool_dispatch(name, args, session_id)
            ok = bool(payload.get('ok', True))
            logger.info('bedrock tool %s: thread=%s ok=%s input=%s output=%s', name, thread_id, ok,
                        str(args)[:200], str(payload)[:200])
            fail_key = (name, json.dumps(args, sort_keys=True, default=str))
            if not ok:
                repeat_failures = repeat_failures + 1 if fail_key == last_failed_key else 1
                last_failed_key = fail_key
                if repeat_failures >= 2:
                    for event in _finalise_inflight(msg_id):
                        yield event
                    yield _bridge_error(f'Stopped: {name} failed twice with identical arguments. Provide the missing arguments or use a coding-capable agent.')
                    return
            else:
                last_failed_key, repeat_failures = None, 0
            finalised_tools.add(call['toolUseId'])
            state: dict[str, Any] = {
                'status': 'completed' if ok else 'error',
                'title': name,
                'input': args if args else None,
                'output': payload if ok else None,
            }
            if not ok:
                state['error'] = _tool_error_text(payload) or 'Tool failed.'
            yield {'type': 'message.part.updated', 'properties': {
                'messageID': msg_id,
                'part': {
                    'id': call['toolUseId'], 'messageID': msg_id, 'type': 'tool', 'tool': name,
                    'state': state,
                },
            }}
            results.append({'toolResult': {
                'toolUseId': call['toolUseId'],
                'content': [{'text': json.dumps(payload, default=str)[:TOOL_RESULT_CHARS]}],
                'status': 'success' if ok else 'error',
            }})
        messages.append({'role': 'user', 'content': results})

    yield {'type': 'session.idle', 'properties': {'sessionID': session_id}}


# --- live probe (is it *actually* working end to end?) -----------------------
PROBE_TEXT = 'Reply with the single word: ok'


def probe_sync(model: str | None = None, *, timeout: float = 30.0) -> dict[str, Any]:
    """One real, minimal Bedrock call — the fastest way to separate
    "config missing" from "config found but AWS refuses the call".

    Never raises: the report always explains what happened.
    """

    import time as _time

    resolved = _resolved()
    model_id = resolve_model(model)
    transport = transport_for_model(model_id)
    report: dict[str, Any] = {
        'ok': False, 'model': model_id, 'transport': transport,
        'region': resolved['region'] or None, 'auth': resolved['auth'],
        'auth_source': resolved['auth_source'],
        'checked_at': _time.strftime('%Y-%m-%dT%H:%M:%SZ', _time.gmtime()),
    }
    if not resolved['configured']:
        report.update({'error': resolved['reason'], 'issues': resolved['issues'],
                       'stage': 'configure'})
        return report
    started = _time.time()
    try:
        if transport == 'mantle':
            import httpx

            payload = {
                'model': model_id,
                'messages': [{'role': 'user', 'content': PROBE_TEXT}],
                'stream': False,
            }
            if model_id.startswith('openai.') or '.openai.gpt-' in model_id:
                payload['max_completion_tokens'] = 16
            else:
                payload['max_tokens'] = 16
            body = json.dumps(payload, separators=(',', ':')).encode()
            url = _mantle_chat_url(model_id)
            response = httpx.post(url, content=body, headers=_mantle_headers(body, url),
                                  timeout=timeout)
            report['http_status'] = response.status_code
            if response.status_code >= 400:
                detail = response.text[:800]
                raise RuntimeError(f'bedrock-mantle HTTP {response.status_code}: {detail}')
            data = response.json()
            choices = data.get('choices') or [{}]
            reply = ((choices[0].get('message') or {}).get('content') or '')[:200]
        else:
            client = _client()
            response = client.converse(
                modelId=model_id,
                messages=[{'role': 'user', 'content': [{'text': PROBE_TEXT}]}],
                inferenceConfig={'maxTokens': 16},
            )
            blocks = (response.get('output') or {}).get('message', {}).get('content') or []
            reply = ''.join(block.get('text', '') for block in blocks)[:200]
            report['usage'] = response.get('usage')
        report.update({
            'ok': True, 'stage': 'invoke', 'reply': reply.strip(),
            'elapsed_ms': int((_time.time() - started) * 1000),
        })
        logger.info('bedrock probe ok: model=%s transport=%s region=%s in %sms',
                    model_id, transport, resolved['region'], report['elapsed_ms'])
    except Exception as error:
        detail = error_detail(error)
        report.update({
            'ok': False, 'stage': 'invoke', 'error': _error_hint(error),
            'elapsed_ms': int((_time.time() - started) * 1000),
            **detail,
        })
        logger.warning('bedrock probe failed: model=%s region=%s auth=%s code=%s status=%s request_id=%s error=%s',
                       model_id, resolved['region'], resolved['auth'],
                       detail.get('error_code'), detail.get('http_status'),
                       detail.get('request_id'), error)
    return report


async def probe(model: str | None = None, *, timeout: float = 30.0) -> dict[str, Any]:
    """Async wrapper — boto3 is blocking, so run it off the event loop."""

    try:
        return await asyncio.wait_for(asyncio.to_thread(probe_sync, model, timeout=timeout),
                                      timeout + 5)
    except asyncio.TimeoutError:
        return {'ok': False, 'stage': 'invoke', 'model': resolve_model(model),
                'error': f'The probe did not finish within {int(timeout)}s.'}
    except Exception as error:
        return {'ok': False, 'stage': 'invoke', 'model': resolve_model(model),
                'error': str(error)[:600]}
