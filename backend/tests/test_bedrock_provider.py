"""AWS Bedrock provider: standalone Converse streaming + tool loop + metering.

The Bedrock client is faked: `converse_stream` returns `{'stream': iter(...)}`
with Converse events, and WireUp tool dispatch is stubbed, so the whole agent
loop runs without AWS or the OpenCode box.
"""

import asyncio
import json
import os

import pytest

import backend.wireup.agent.agent_box as agent_box
import backend.wireup.agent.bedrock_env as bedrock_env_module
import backend.wireup.agent.bedrock_provider as bedrock_provider
import backend.wireup.accounts.usage_pricing as usage_pricing


def _clear_bedrock(monkeypatch) -> None:
    """Ignore developer credentials from .env, runtime files and JSON blobs."""
    for name in list(os.environ):
        lowered = name.lower()
        if ('aws' in lowered or 'bedrock' in lowered
                or lowered in {'wireup_secrets_json', 'aws_secrets_json'}):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(bedrock_env_module, 'env_file_candidates', lambda: [])
    monkeypatch.setattr(bedrock_env_module, 'read_runtime_config', lambda: {})
    monkeypatch.setattr(bedrock_env_module, 'read_secrets_json', lambda: ({}, 'none'))


# --- pure helpers -----------------------------------------------------------
def test_build_messages_merges_and_starts_with_user():
    history = [
        {'role': 'assistant', 'text': 'stale'},
        {'role': 'user', 'text': 'first'},
        {'role': 'user', 'text': 'second'},
        {'role': 'assistant', 'text': 'answer'},
        {'role': 'user', 'text': 'now this'},
        {'role': 'assistant', 'text': ''},
    ]
    messages = bedrock_provider.build_messages(history)
    assert [m['role'] for m in messages] == ['user', 'assistant', 'user']
    assert messages[0]['content'][0]['text'] == 'first\n\nsecond'


def test_tool_config_exposes_wireup_tools_as_converse_specs():
    specs = bedrock_provider.tool_config()['tools']
    names = {spec['toolSpec']['name'] for spec in specs}
    assert {'select_project', 'read_project', 'connect_wire', 'generate_firmware'} <= names
    for spec in specs:
        assert spec['toolSpec']['inputSchema']['json']['type'] == 'object'
        assert spec['toolSpec']['description']


def test_model_resolution_and_configuration(monkeypatch):
    _clear_bedrock(monkeypatch)
    monkeypatch.delenv('BEDROCK_DEFAULT_MODEL', raising=False)
    assert bedrock_provider.default_model() == 'moonshotai.kimi-k2.5'
    assert bedrock_provider.resolve_model(None) == 'moonshotai.kimi-k2.5'
    assert bedrock_provider.resolve_model('auto') == 'moonshotai.kimi-k2.5'
    assert bedrock_provider.resolve_model('global.anthropic.claude-sonnet-5') == 'global.anthropic.claude-sonnet-5'

    monkeypatch.delenv('AWS_REGION', raising=False)
    monkeypatch.delenv('BEDROCK_REGION', raising=False)
    assert bedrock_provider.configured() is False
    monkeypatch.setenv('AWS_REGION', 'us-east-1')
    assert bedrock_provider.configured() is False  # region without credentials
    monkeypatch.setenv('AWS_BEARER_TOKEN_BEDROCK', 'token')
    assert bedrock_provider.configured() is True
    status = bedrock_provider.status()
    assert status['api'] == 'converse' and status['auth'] == 'bearer'
    assert status['transports'] == ['converse', 'mantle']
    assert any(model['id'] == 'moonshotai.kimi-k2.5' for model in status['models'])
    assert any(model['id'] == 'openai.gpt-5.6-luna' for model in status['models'])


def test_transport_resolution(monkeypatch):
    monkeypatch.delenv('BEDROCK_TRANSPORT', raising=False)
    assert bedrock_provider.transport_for_model('moonshotai.kimi-k2.5') == 'converse'
    assert bedrock_provider.transport_for_model('openai.gpt-5.6-luna') == 'mantle'
    # runtime inference profiles stay on Converse even for GPT models
    assert bedrock_provider.transport_for_model('global.openai.gpt-5.6-luna') == 'converse'
    monkeypatch.setenv('BEDROCK_TRANSPORT', 'mantle')
    assert bedrock_provider.transport_for_model('moonshotai.kimi-k2.5') == 'mantle'

    monkeypatch.setenv('AWS_REGION', 'us-east-1')
    assert bedrock_provider._mantle_chat_url('openai.gpt-5.6-luna') == (
        'https://bedrock-mantle.us-east-1.api.aws/openai/v1/chat/completions')
    assert bedrock_provider._mantle_chat_url('moonshotai.kimi-k2.5') == (
        'https://bedrock-mantle.us-east-1.api.aws/v1/chat/completions')


def test_openai_tools_and_messages_shapes():
    tools = bedrock_provider.openai_tools()
    names = {tool['function']['name'] for tool in tools}
    assert {'select_project', 'read_project'} <= names
    assert all(tool['type'] == 'function' for tool in tools)
    assert all(tool['function']['parameters']['type'] == 'object' for tool in tools)

    messages = bedrock_provider.build_openai_messages(
        [{'role': 'user', 'text': 'hi'}, {'role': 'assistant', 'text': 'hello'}], 'SYS')
    assert messages[0] == {'role': 'system', 'content': 'SYS'}
    assert [m['role'] for m in messages[1:]] == ['user', 'assistant']


# --- usage extraction/pricing ------------------------------------------------
def test_usage_from_opencode_info():
    info = {'id': 'm1', 'modelID': 'big-pickle', 'providerID': 'opencode', 'cost': 0.02,
            'tokens': {'input': 1000, 'output': 50, 'reasoning': 5, 'cache': {'read': 40, 'write': 2}}}
    usage = usage_pricing.usage_from_opencode_info(info)
    assert usage['input_tokens'] == 1000 and usage['cache_read_tokens'] == 40
    assert usage['cost_usd'] == 0.02
    assert usage_pricing.usage_from_opencode_info({'id': 'm2'}) is None


def test_usage_from_converse_prices_kimi():
    usage = usage_pricing.usage_from_converse(
        {'inputTokens': 1_000_000, 'outputTokens': 100_000}, model='moonshotai.kimi-k2.5')
    assert usage['cost_usd'] == pytest.approx(0.60 + 0.30)
    unknown = usage_pricing.usage_from_converse({'inputTokens': 10}, model='mystery.model-v9')
    assert unknown['cost_usd'] is None


def test_usage_from_openai_splits_cache_and_reasoning_and_prices_luna():
    usage = usage_pricing.usage_from_openai({
        'prompt_tokens': 1_000_000, 'completion_tokens': 100_000,
        'prompt_tokens_details': {'cached_tokens': 100_000},
        'completion_tokens_details': {'reasoning_tokens': 10_000},
    }, model='openai.gpt-5.6-luna')
    assert usage['input_tokens'] == 900_000 and usage['cache_read_tokens'] == 100_000
    assert usage['output_tokens'] == 90_000 and usage['reasoning_tokens'] == 10_000
    # 0.9M*$0.22 + (90k+10k reasoning)*$1.32 + 100k*$0.022
    assert usage['cost_usd'] == pytest.approx(0.198 + 0.132 + 0.0022)


def test_totals_sum_latest_per_message():
    totals = usage_pricing.totals_from_messages({
        'a': {'input_tokens': 10, 'output_tokens': 1, 'cost_usd': 0.001, 'model': 'x', 'provider': 'p'},
        'b': {'input_tokens': 20, 'output_tokens': 2, 'cost_usd': 0.002, 'model': 'x', 'provider': 'p'},
    })
    assert totals['input_tokens'] == 30 and totals['output_tokens'] == 3
    assert totals['cost_usd'] == pytest.approx(0.003)


# --- the streamed agent loop --------------------------------------------------
def _text_stream(text, usage):
    return {'stream': iter([
        {'messageStart': {'role': 'assistant'}},
        {'contentBlockDelta': {'contentBlockIndex': 0, 'delta': {'text': text}}},
        {'messageStop': {'stopReason': 'end_turn'}},
        {'metadata': {'usage': usage}},
    ])}


def _tool_stream():
    return {'stream': iter([
        {'messageStart': {'role': 'assistant'}},
        {'contentBlockStart': {'contentBlockIndex': 0,
                               'start': {'toolUse': {'toolUseId': 't1', 'name': 'read_project'}}}},
        {'contentBlockDelta': {'contentBlockIndex': 0, 'delta': {'toolUse': {'input': '{"project_id": "p1"}'}}}},
        {'contentBlockStop': {'contentBlockIndex': 0}},
        {'messageStop': {'stopReason': 'tool_use'}},
        {'metadata': {'usage': {'inputTokens': 500, 'outputTokens': 20}}},
    ])}


class FakeBedrock:
    def __init__(self, streams):
        self.streams = list(streams)
        self.calls = []

    def converse_stream(self, **kwargs):
        self.calls.append(kwargs)
        return self.streams.pop(0)


@pytest.fixture()
def bedrock_env(monkeypatch):
    monkeypatch.setenv('AWS_REGION', 'us-east-1')
    monkeypatch.setenv('AWS_BEARER_TOKEN_BEDROCK', 'token')
    bedrock_provider._clients.clear()
    dispatched = []

    async def fake_dispatch(name, args, session_id):
        dispatched.append((name, args, session_id))
        return {'ok': True, 'result': {'components': []}}

    monkeypatch.setattr(bedrock_provider, 'tool_dispatch', fake_dispatch)
    yield dispatched
    bedrock_provider._clients.clear()


async def _collect_events(fake):
    events = []
    async for event in bedrock_provider.stream_turn(
        thread_id='thread-1', history=[{'role': 'user', 'text': 'build it'}],
        model='moonshotai.kimi-k2.5', project_id='p1', project_name='Blinker',
    ):
        events.append(event)
    return events


def test_stream_turn_runs_tool_loop_and_meters_usage(bedrock_env, monkeypatch):
    dispatched = bedrock_env
    fake = FakeBedrock([_tool_stream(), _text_stream('Done.', {'inputTokens': 700, 'outputTokens': 40})])
    monkeypatch.setattr(bedrock_provider, '_new_client', lambda region, **_kwargs: fake)

    events = asyncio.run(_collect_events(fake))

    # project pre-selected, then the model's tool call executed in-session
    assert dispatched[0] == ('select_project', {'project_id': 'p1'}, 'bedrock:thread-1')
    assert ('read_project', {'project_id': 'p1'}, 'bedrock:thread-1') in dispatched
    # second Converse call received the tool result
    follow_up = fake.calls[1]['messages']
    assert follow_up[-1]['content'][0]['toolResult']['status'] == 'success'
    assert fake.calls[0]['toolConfig']['tools']  # tools offered

    deltas = [e for e in events if e['type'] == 'message.part.delta']
    assert ''.join(e['properties']['delta'] for e in deltas) == 'Done.'
    assert events[-1]['type'] == 'session.idle'

    # usage flows through the shared _collect ledger untouched
    captured = {'text': '', 'tools': [], 'model': 'auto', 'error': None, 'provider': None, 'usage_by_message': {}}
    for event in events:
        agent_box._collect(event, captured)
    totals = usage_pricing.totals_from_messages(captured['usage_by_message'])
    assert totals['input_tokens'] == 1200 and totals['output_tokens'] == 60
    assert totals['provider'] == 'amazon-bedrock'
    assert totals['cost_usd'] > 0
    assert captured['text'] == 'Done.'
    assert captured['tools'][0]['name'] == 'read_project'


def _sse(chunk):
    return 'data: ' + json.dumps(chunk)


def test_mantle_stream_turn_runs_tool_loop_and_meters_usage(bedrock_env, monkeypatch):
    dispatched = bedrock_env
    calls = []

    async def fake_lines(payload, *, model_id):
        calls.append((model_id, payload))
        if len(calls) == 1:
            yield _sse({'choices': [{'delta': {'tool_calls': [
                {'index': 0, 'id': 'call_1', 'function': {'name': 'read_project', 'arguments': ''}}]}}]})
            yield _sse({'choices': [{'delta': {'tool_calls': [
                {'index': 0, 'function': {'arguments': '{"project_id": "p1"}'}}]},
                'finish_reason': 'tool_calls'}]})
            yield _sse({'choices': [], 'usage': {'prompt_tokens': 500, 'completion_tokens': 20}})
            yield 'data: [DONE]'
        else:
            yield _sse({'choices': [{'delta': {'content': 'Done.'}, 'finish_reason': 'stop'}]})
            yield _sse({'choices': [], 'usage': {
                'prompt_tokens': 700, 'completion_tokens': 40,
                'completion_tokens_details': {'reasoning_tokens': 5}}})
            yield 'data: [DONE]'

    monkeypatch.setattr(bedrock_provider, '_mantle_stream_lines', fake_lines)

    async def run():
        return [event async for event in bedrock_provider.stream_turn(
            thread_id='thread-1', history=[{'role': 'user', 'text': 'build it'}],
            model='openai.gpt-5.6-luna', project_id='p1', project_name='Blinker')]

    events = asyncio.run(run())

    assert dispatched[0] == ('select_project', {'project_id': 'p1'}, 'bedrock:thread-1')
    assert ('read_project', {'project_id': 'p1'}, 'bedrock:thread-1') in dispatched
    # GPT payload dialect: max_completion_tokens + reasoning effort, no temperature
    first_payload = calls[0][1]
    assert calls[0][0] == 'openai.gpt-5.6-luna'
    assert 'max_completion_tokens' in first_payload and 'temperature' not in first_payload
    assert first_payload['tools'] and first_payload['messages'][0]['role'] == 'system'
    # second call carries the assistant tool_calls + tool result messages
    follow_up = calls[1][1]['messages']
    assert follow_up[-2]['role'] == 'assistant' and follow_up[-2]['tool_calls'][0]['id'] == 'call_1'
    assert follow_up[-1]['role'] == 'tool' and follow_up[-1]['tool_call_id'] == 'call_1'

    deltas = [e for e in events if e['type'] == 'message.part.delta']
    assert ''.join(e['properties']['delta'] for e in deltas) == 'Done.'
    assert events[-1]['type'] == 'session.idle'

    captured = {'text': '', 'tools': [], 'model': 'auto', 'error': None, 'provider': None, 'usage_by_message': {}}
    for event in events:
        agent_box._collect(event, captured)
    totals = usage_pricing.totals_from_messages(captured['usage_by_message'])
    assert totals['input_tokens'] == 1200
    assert totals['output_tokens'] == 55 and totals['reasoning_tokens'] == 5
    assert totals['provider'] == 'amazon-bedrock' and totals['model'] == 'openai.gpt-5.6-luna'
    assert totals['cost_usd'] > 0
    assert captured['tools'][0]['name'] == 'read_project'


def test_stream_turn_reports_missing_configuration(monkeypatch):
    _clear_bedrock(monkeypatch)
    for var in ('AWS_REGION', 'BEDROCK_REGION', 'AWS_DEFAULT_REGION', 'AWS_BEARER_TOKEN_BEDROCK',
                'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_PROFILE'):
        monkeypatch.delenv(var, raising=False)

    async def run():
        return [event async for event in bedrock_provider.stream_turn(
            thread_id='t', history=[{'role': 'user', 'text': 'hi'}])]

    events = asyncio.run(run())
    assert events == [{'type': 'bridge.error', 'properties': events[0]['properties']}]
    assert 'not configured' in events[0]['properties']['message']


# --- full thread turn over HTTP (no box configured at all) --------------------
@pytest.fixture()
def thread_store(tmp_path, monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import backend.wireup.agent.agent_threads as agent_threads
    from backend.wireup.core.db_models import AgentMessage, AgentThread

    agent_threads._available = None
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "bedrock.db"}')

    async def build():
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: AgentThread.__table__.create(sync))
            await conn.run_sync(lambda sync: AgentMessage.__table__.create(sync))

    asyncio.run(build())
    sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(agent_threads, 'AsyncSessionLocal', sessionmaker)
    yield sessionmaker
    agent_threads._available = None


def test_bedrock_thread_turn_saves_usage_without_a_box(thread_store, bedrock_env, monkeypatch):
    from fastapi.testclient import TestClient
    from sqlalchemy import select

    from backend.app import create_app
    from backend.wireup.core.db_models import AgentMessage

    fake = FakeBedrock([_text_stream('Wired and ready.', {'inputTokens': 1234, 'outputTokens': 56})])
    monkeypatch.setattr(bedrock_provider, '_new_client', lambda region, **_kwargs: fake)
    monkeypatch.delenv('OPENCODE_BASE_URL', raising=False)  # the box is irrelevant

    with TestClient(create_app(api_key='test')) as client:
        thread = client.post('/api/agent/threads', json={}).json()['thread']
        response = client.post(f'/api/agent/threads/{thread["id"]}/messages', json={
            'text': 'blink an LED', 'provider': 'bedrock', 'model': 'moonshotai.kimi-k2.5',
            'project_id': 'p1', 'project_name': 'Blinker',
        })
        assert response.status_code == 200
        assert 'Wired and ready.' in response.text

    async def rows():
        async with thread_store() as db:
            return list(await db.scalars(select(AgentMessage).order_by(AgentMessage.created_at)))

    messages = asyncio.run(rows())
    user_row, assistant_row = messages
    assert user_row.project_id == 'p1' and user_row.project_name == 'Blinker'
    assert assistant_row.provider == 'amazon-bedrock'
    assert assistant_row.model == 'moonshotai.kimi-k2.5'
    assert assistant_row.input_tokens == 1234 and assistant_row.output_tokens == 56
    assert assistant_row.cost_usd > 0
    assert json.loads(json.dumps({'ok': True}))  # keep json import meaningful


# --- Milestone 5: self-correcting validation payloads reach the model --------


def _tool_stream_named(name, raw_input):
    return {'stream': iter([
        {'messageStart': {'role': 'assistant'}},
        {'contentBlockStart': {'contentBlockIndex': 0,
                               'start': {'toolUse': {'toolUseId': 't1', 'name': name}}}},
        {'contentBlockDelta': {'contentBlockIndex': 0, 'delta': {'toolUse': {'input': raw_input}}}},
        {'contentBlockStop': {'contentBlockIndex': 0}},
        {'messageStop': {'stopReason': 'tool_use'}},
        {'metadata': {'usage': {'inputTokens': 500, 'outputTokens': 20}}},
    ])}


def test_stream_turn_feeds_self_correcting_payload_to_model(bedrock_env, monkeypatch):
    """A tool dispatch that returns the shared actionable validation payload is
    fed back to the model as an error toolResult, so the next turn can use the
    listed valid options instead of retrying the same arguments."""
    calls = []

    async def fake_dispatch(name, args, session_id):
        if name == 'set_board':
            return {
                'ok': False,
                'status': 'error',
                'error': {
                    'kind': 'invalid_hardware_argument',
                    'tool': 'set_board',
                    'message': 'Unsupported board. Select a board from the hardware catalog.',
                },
                'valid_options': {'boards': ['arduino-uno', 'pi-pico']},
                'recovery': 'Call set_board again using one of the listed valid options.',
            }
        return {'ok': True, 'result': {}}

    monkeypatch.setattr(bedrock_provider, 'tool_dispatch', fake_dispatch)
    fake = FakeBedrock([
        _tool_stream_named('set_board', '{"board": "mega-r3"}'),
        _text_stream('Using arduino-uno instead.', {'inputTokens': 600, 'outputTokens': 30}),
    ])
    monkeypatch.setattr(bedrock_provider, '_new_client', lambda region, **_kwargs: fake)

    events = asyncio.run(_collect_events(fake))

    follow_up = fake.calls[1]['messages']
    tool_result = follow_up[-1]['content'][0]['toolResult']
    assert tool_result['status'] == 'error'
    payload_text = tool_result['content'][0]['text']
    assert 'valid_options' in payload_text
    assert 'arduino-uno' in payload_text
    assert 'recovery' in payload_text
    # The model is not cut off: the turn ends with its corrected text answer.
    deltas = [e for e in events if e['type'] == 'message.part.delta']
    assert ''.join(e['properties']['delta'] for e in deltas) == 'Using arduino-uno instead.'
    assert events[-1]['type'] == 'session.idle'
