"""Saved agent conversations: the history has to outlive the box."""

import json

import httpx
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.wireup.agent.agent_box as agent_box
import backend.wireup.agent.agent_threads as agent_threads
from backend.app import create_app
from backend.wireup.core.db_models import AgentMessage, AgentThread, User

BOX = 'http://box.local'


@pytest.fixture(autouse=True)
def fresh_history_state():
    """The availability probe is cached for /status; tests must not inherit it."""

    agent_threads._available = None
    yield
    agent_threads._available = None


@pytest.fixture()
def client():
    with TestClient(create_app(api_key='test')) as test_client:
        yield test_client


@pytest.fixture()
def store(tmp_path, monkeypatch):
    """A throwaway SQLite database holding only the two history tables."""

    import asyncio

    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "history.db"}')

    async def build():
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: User.__table__.create(sync))
            await conn.run_sync(lambda sync: AgentThread.__table__.create(sync))
            await conn.run_sync(lambda sync: AgentMessage.__table__.create(sync))

    asyncio.run(build())
    sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(agent_threads, 'AsyncSessionLocal', sessionmaker)
    monkeypatch.setattr(agent_box, 'agent_threads', agent_threads)
    yield sessionmaker


@pytest.fixture()
def wired(monkeypatch):
    def install(handler):
        def factory(base_url=None, **kwargs):
            kwargs.pop('timeout', None)
            return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=base_url or BOX)

        monkeypatch.setattr(agent_box, '_new_client', factory)
        monkeypatch.setenv('OPENCODE_BASE_URL', BOX)
        monkeypatch.setenv('OPENCODE_SERVER_PASSWORD', 'boxpass')
        agent_box._clients.clear()
        agent_box._recoveries.clear()

    return install


def sse_body(*events):
    return ''.join(f'data: {json.dumps(event)}\n\n' for event in events).encode()


def test_a_conversation_is_saved_and_listed(client, store):
    created = client.post('/api/agent/threads', json={}).json()['thread']
    assert created['title'] is None

    listed = client.get('/api/agent/threads').json()
    assert listed['persisted'] is True
    assert [thread['id'] for thread in listed['threads']] == [created['id']]
    assert listed['threads'][0]['messages'] == 0


def test_history_survives_without_the_box(client, store):
    """The whole point: the box forgets, the database does not."""

    thread = client.post('/api/agent/threads', json={}).json()['thread']

    import asyncio

    asyncio.run(agent_threads.append_message(thread['id'], role='user', text='add an LED on D13',
                                             title='add an LED on D13'))
    asyncio.run(agent_threads.append_message(thread['id'], role='assistant', text='Wired it.',
                                             model='big-pickle', tools=[{'id': 't1', 'name': 'connect_wire',
                                                                         'status': 'completed'}]))

    body = client.get(f'/api/agent/threads/{thread["id"]}/messages').json()
    assert body['persisted'] is True
    assert body['box_session'] is False
    assert [(item['role'], item['text']) for item in body['messages']] == [
        ('user', 'add an LED on D13'), ('assistant', 'Wired it.')]
    assert body['messages'][1]['model'] == 'big-pickle'
    assert body['messages'][1]['tools'][0]['name'] == 'connect_wire'


def test_one_account_never_sees_another_clients_conversation(client, store, monkeypatch):
    thread = client.post('/api/agent/threads', json={}).json()['thread']

    monkeypatch.setattr(agent_box, 'owner_key', lambda request: 'user:someone-else')
    assert client.get('/api/agent/threads').json()['threads'] == []
    assert client.get(f'/api/agent/threads/{thread["id"]}/messages').status_code == 404
    assert client.delete(f'/api/agent/threads/{thread["id"]}').status_code == 404


def test_deleting_a_conversation_removes_its_messages(client, store):
    thread = client.post('/api/agent/threads', json={}).json()['thread']

    import asyncio

    asyncio.run(agent_threads.append_message(thread['id'], role='user', text='hi'))
    assert client.delete(f'/api/agent/threads/{thread["id"]}').status_code == 200
    assert client.get('/api/agent/threads').json()['threads'] == []
    assert asyncio.run(agent_threads.history(thread['id'], 'local')) == []


def test_history_says_so_when_the_database_is_down(client, monkeypatch):
    def broken():
        raise RuntimeError('database unreachable')

    monkeypatch.setattr(agent_threads, 'AsyncSessionLocal', broken)
    listed = client.get('/api/agent/threads').json()
    assert listed['persisted'] is False
    assert 'database' in listed['warning']
    assert client.post('/api/agent/threads', json={}).status_code == 503


def test_a_prompt_streams_and_saves_both_turns(client, store, wired):
    session = {'id': 'ses_box1'}
    posted = []

    def handler(request):
        if request.url.path == '/api/event':
            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=sse_body(
                {'type': 'session.step.started', 'data': {
                    'sessionID': 'ses_box1', 'assistantMessageID': 'm1', 'agent': 'build',
                    'model': {'providerID': 'wireup-relay', 'id': 'big-pickle'}, 'started': 1}},
                {'type': 'session.text.delta', 'data': {
                    'sessionID': 'ses_box1', 'assistantMessageID': 'm1', 'ordinal': 0,
                    'delta': 'An LED on D13. '}},
                {'type': 'session.tool.called', 'data': {
                    'sessionID': 'ses_box1', 'assistantMessageID': 'm1', 'id': 'tool1',
                    'name': 'connect_wire', 'input': {'pin': 'D13'}, 'executed': True}},
                {'type': 'session.tool.success', 'data': {
                    'sessionID': 'ses_box1', 'assistantMessageID': 'm1', 'id': 'tool1',
                    'name': 'connect_wire', 'content': [{'type': 'text', 'text': 'connected'}],
                    'metadata': {'title': 'D13 -> LED'}, 'executed': True}},
                {'type': 'session.text.delta', 'data': {
                    'sessionID': 'ses_box1', 'assistantMessageID': 'm1', 'ordinal': 0, 'delta': 'Done.'}},
                {'type': 'session.step.ended', 'data': {
                    'sessionID': 'ses_box1', 'assistantMessageID': 'm1', 'cost': 0.0001,
                    'tokens': {'input': 12, 'output': 7, 'reasoning': 0, 'cache': {'read': 0, 'write': 0}}}},
                {'type': 'session.execution.succeeded', 'data': {'sessionID': 'ses_box1'}},
            ))
        if request.url.path == '/api/session' and request.method == 'POST':
            return httpx.Response(200, json={'data': session})
        if request.url.path.endswith('/prompt'):
            posted.append(json.loads(request.content))
            return httpx.Response(204)
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    thread = client.post('/api/agent/threads', json={}).json()['thread']

    with client.stream('POST', f'/api/agent/threads/{thread["id"]}/messages',
                       json={'text': 'add an LED on D13'}) as response:
        assert response.status_code == 200
        text = ''.join(response.iter_text())

    assert posted[0] == {'text': 'add an LED on D13', 'delivery': 'steer'}
    assert 'An LED on D13.' in text and 'bridge.prompt_accepted' in text

    saved = client.get(f'/api/agent/threads/{thread["id"]}/messages').json()
    assert saved['box_session'] is True
    assert [(item['role'], item['text']) for item in saved['messages']] == [
        ('user', 'add an LED on D13'),
        ('assistant', 'An LED on D13. Done.'),
    ]
    assert saved['messages'][1]['model'] == 'big-pickle'
    assert saved['messages'][1]['tools'] == [{'id': 'tool1', 'name': 'connect_wire',
        # `output` is the tool's result payload, kept so the transcript shows what
        # the agent actually did, not only that a tool ran.
                                              'status': 'completed', 'title': 'D13 -> LED',
                                              'output': '[{"type": "text", "text": "connected"}]'}]
    # The title comes from the first user turn, so the list is readable.
    assert client.get('/api/agent/threads').json()['threads'][0]['title'] == 'add an LED on D13'


def test_a_restarted_box_keeps_the_history_and_rebinds_the_session(client, store, wired, monkeypatch):
    def handler(request):
        if request.url.path == '/api/event':
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  content=sse_body({'type': 'session.idle', 'properties': {'sessionID': 'ses_new'}}))
        if request.url.path == '/api/session' and request.method == 'POST':
            return httpx.Response(200, json={'data': {'id': 'ses_new'}})
        if request.url.path.endswith('/prompt'):
            if 'ses_old' in request.url.path:
                return httpx.Response(404, json={'error': 'session not found'})
            return httpx.Response(204)
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    thread = client.post('/api/agent/threads', json={}).json()['thread']
    import asyncio

    asyncio.run(agent_threads.append_message(thread['id'], role='user', text='earlier turn'))
    asyncio.run(agent_threads.set_box_session(thread['id'], 'ses_old'))

    with client.stream('POST', f'/api/agent/threads/{thread["id"]}/messages',
                       json={'text': 'after the restart'}) as response:
        text = ''.join(response.iter_text())

    assert 'bridge.session_replaced' in text
    saved = client.get(f'/api/agent/threads/{thread["id"]}/messages').json()
    assert [item['text'] for item in saved['messages']][0] == 'earlier turn'  # nothing was lost
    assert saved['box_session'] is True


def test_stop_reaches_the_box_session_behind_the_thread(client, store, wired):
    seen = {}

    def handler(request):
        seen['path'] = request.url.path
        return httpx.Response(200, json={'ok': True})

    wired(handler)
    thread = client.post('/api/agent/threads', json={}).json()['thread']
    import asyncio

    asyncio.run(agent_threads.set_box_session(thread['id'], 'ses_box9'))

    assert client.post(f'/api/agent/threads/{thread["id"]}/abort').json()['ok'] is True
    assert seen['path'] == '/api/session/ses_box9/interrupt'


def test_status_says_whether_a_chat_can_be_saved(client, store, wired):
    def handler(request):
        if request.url.path == '/api/info':
            return httpx.Response(200, json={'data': {'version': '2.2.5', 'pid': 42}})
        if request.url.path == '/api/config':
            return httpx.Response(200, json={'location': {}, 'data': []})
        if request.url.path == '/state':
            return httpx.Response(200, json={'serving': 'a', 'available': ['a']})
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    assert client.get('/api/agent/status').json()['history'] == {'database': True}


def test_status_admits_when_history_cannot_be_saved(client, wired, monkeypatch):
    def broken():
        raise RuntimeError('database unreachable')

    monkeypatch.setattr(agent_threads, 'AsyncSessionLocal', broken)
    monkeypatch.setattr(agent_threads, '_available', None)

    def handler(request):
        if request.url.path == '/api/info':
            return httpx.Response(200, json={'data': {'version': '2.2.5', 'pid': 42}})
        if request.url.path == '/api/config':
            return httpx.Response(200, json={'location': {}, 'data': []})
        if request.url.path == '/state':
            return httpx.Response(200, json={'serving': 'a', 'available': ['a']})
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    assert client.get('/api/agent/status').json()['history'] == {'database': False}


def test_thread_prompt_waits_out_render_cold_start_and_completes_turn(client, store, wired, monkeypatch):
    monkeypatch.setenv('AGENT_BOX_WAKE_TIMEOUT', '4')
    counts = {'session': 0, 'event': 0}

    def handler(request):
        if request.url.path == '/api/session' and request.method == 'POST':
            counts['session'] += 1
            if counts['session'] == 1:
                raise httpx.ConnectError('container waking up', request=request)
            if counts['session'] == 2:
                return httpx.Response(503, text='Service Unavailable')
            return httpx.Response(200, json={'data': {'id': 'ses_woke'}})
        if request.url.path == '/api/event':
            counts['event'] += 1
            if counts['event'] == 1:
                return httpx.Response(502, text='Bad Gateway')
            return httpx.Response(
                200,
                headers={'content-type': 'text/event-stream'},
                content=sse_body(
                    {'type': 'message.part.delta', 'properties': {'sessionID': 'ses_woke', 'messageID': 'm1', 'delta': 'Awake and ready!'}},
                    {'type': 'session.idle', 'properties': {'sessionID': 'ses_woke'}},
                ),
            )
        if request.url.path.endswith('/prompt'):
            return httpx.Response(204)
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    thread = client.post('/api/agent/threads', json={}).json()['thread']

    with client.stream('POST', f'/api/agent/threads/{thread["id"]}/messages', json={'text': 'hello after sleep'}) as response:
        assert response.status_code == 200
        body = ''.join(response.iter_text())

    assert ': connecting' in body
    assert 'Awake and ready!' in body
    assert counts['session'] == 3
    assert counts['event'] == 2


def test_thread_prompt_injects_project_context_server_side_strips_user_echo_and_keeps_multipart_text(
    client, store, wired
):
    posted = []

    def handler(request):
        if request.url.path == '/api/session' and request.method == 'POST':
            return httpx.Response(200, json={'data': {'id': 'ses_proj'}})
        if request.url.path == '/api/session/ses_proj/prompt':
            body = json.loads(request.content)
            posted.append(body)
            sent_text = body['text']
            assert '[Active WireUp project_id: 013da890881f ("Traffic Light")' in sent_text
            return httpx.Response(204)
        if request.url.path == '/api/event':
            return httpx.Response(
                200,
                headers={'content-type': 'text/event-stream'},
                content=sse_body(
                    # OpenCode echoes the user message (part.updated before message.updated!)
                    {
                        'type': 'message.part.updated',
                        'properties': {
                            'sessionID': 'ses_proj',
                            'messageID': 'msg_user',
                            'part': {
                                'id': 'prt_u',
                                'messageID': 'msg_user',
                                'type': 'text',
                                'text': '[Active WireUp project_id: 013da890881f ("Traffic Light").]\n\nBuild a 3-LED traffic light',
                            },
                        },
                    },
                    {
                        'type': 'message.updated',
                        'properties': {'info': {'id': 'msg_user', 'sessionID': 'ses_proj', 'role': 'user'}},
                    },
                    # Multi-part assistant turn across a tool call
                    {
                        'type': 'message.part.delta',
                        'properties': {'sessionID': 'ses_proj', 'messageID': 'msg_asst', 'partID': 'prt_1', 'delta': 'Wiring the 3 LEDs.'},
                    },
                    {
                        'type': 'message.part.updated',
                        'properties': {
                            'sessionID': 'ses_proj',
                            'part': {'id': 'prt_1', 'messageID': 'msg_asst', 'type': 'text', 'text': 'Wiring the 3 LEDs.'},
                        },
                    },
                    {
                        'type': 'message.part.updated',
                        'properties': {
                            'sessionID': 'ses_proj',
                            'part': {
                                'id': 'tool_1',
                                'messageID': 'msg_asst',
                                'type': 'tool',
                                'tool': 'add_component',
                                'state': {'status': 'completed', 'title': 'Added red LED'},
                            },
                        },
                    },
                    {
                        'type': 'message.part.updated',
                        'properties': {
                            'sessionID': 'ses_proj',
                            'part': {'id': 'prt_2', 'messageID': 'msg_asst', 'type': 'text', 'text': ''},
                        },
                    },
                    {
                        'type': 'message.part.delta',
                        'properties': {'sessionID': 'ses_proj', 'messageID': 'msg_asst', 'partID': 'prt_2', 'delta': 'Compiled and verified!'},
                    },
                    {
                        'type': 'message.part.updated',
                        'properties': {
                            'sessionID': 'ses_proj',
                            'part': {'id': 'prt_1', 'messageID': 'msg_asst', 'type': 'text', 'text': 'Wiring the 3 LEDs.'},
                        },
                    },
                    {'type': 'session.idle', 'properties': {'sessionID': 'ses_proj'}},
                ),
            )
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    thread = client.post('/api/agent/threads', json={}).json()['thread']

    with client.stream(
        'POST',
        f'/api/agent/threads/{thread["id"]}/messages',
        json={
            'text': 'Build a 3-LED traffic light',
            'project_id': '013da890881f',
            'project_name': 'Traffic Light',
        },
    ) as response:
        assert response.status_code == 200
        stream_text = ''.join(response.iter_text())

    # Stream must NEVER leak the bracketed workspace routing header
    assert '[Active WireUp project_id:' not in stream_text
    assert 'msg_user' not in stream_text
    assert 'Wiring the 3 LEDs.' in stream_text
    assert 'Compiled and verified!' in stream_text

    saved = client.get(f'/api/agent/threads/{thread["id"]}/messages').json()['messages']
    assert [(m['role'], m['text']) for m in saved] == [
        ('user', 'Build a 3-LED traffic light'),
        ('assistant', 'Wiring the 3 LEDs.\n\nCompiled and verified!'),
    ]
    assert len(posted) == 1




def test_bedrock_turn_routes_through_the_box_with_the_right_provider(client, store, wired, monkeypatch):
    """Box configured: a Bedrock turn reaches OpenCode as wireup-bedrock[-mantle]."""
    monkeypatch.delenv('BEDROCK_TRANSPORT', raising=False)
    # Routing is what this asserts, so pretend we are the hosted deployment:
    # locally every Bedrock turn stays in-process on purpose, and without this
    # the test would pass or fail on how the sandbox happens to be configured
    # instead of on whether the turn reaches the box's provider block.
    monkeypatch.setattr(agent_box, '_is_local_dev', lambda: False)
    posted = []
    selected = []

    def handler(request):
        if request.url.path.endswith('/model'):
            selected.append(json.loads(request.content))
            return httpx.Response(204)
        if request.url.path == '/api/event':
            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=sse_body(
                {'type': 'message.part.delta', 'properties': {'sessionID': 'ses_br', 'messageID': 'm1', 'delta': 'Wired.'}},
                {'type': 'session.idle', 'properties': {'sessionID': 'ses_br'}},
            ))
        if request.url.path == '/api/session' and request.method == 'POST':
            return httpx.Response(200, json={'data': {'id': 'ses_br'}})
        if request.url.path.endswith('/prompt'):
            posted.append(json.loads(request.content))
            return httpx.Response(204)
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    thread = client.post('/api/agent/threads', json={}).json()['thread']

    # Mantle model → the box's /mantle provider block.
    with client.stream('POST', f'/api/agent/threads/{thread["id"]}/messages',
                       json={'text': 'blink', 'provider': 'bedrock', 'model': 'openai.gpt-5.6-luna'}) as response:
        assert response.status_code == 200
        assert 'Wired.' in ''.join(response.iter_text())
    assert posted[0] == {'text': 'blink', 'delivery': 'steer'}
    assert selected[0] == {'model': {'providerID': 'wireup-bedrock-mantle', 'id': 'openai.gpt-5.6-luna'}}

    # Converse model (default Kimi) → the box's Converse provider block.
    posted.clear()
    selected.clear()
    with client.stream('POST', f'/api/agent/threads/{thread["id"]}/messages',
                       json={'text': 'again', 'provider': 'bedrock'}) as response:
        assert response.status_code == 200
        ''.join(response.iter_text())
    assert posted[0] == {'text': 'again', 'delivery': 'steer'}
    assert selected[0] == {'model': {'providerID': 'wireup-bedrock', 'id': 'moonshotai.kimi-k2.5'}}

    saved = client.get(f'/api/agent/threads/{thread["id"]}/messages').json()['messages']
    assert [item['role'] for item in saved] == ['user', 'assistant', 'user', 'assistant']


def test_bedrock_turn_falls_back_to_standalone_converse_without_a_box(client, store, monkeypatch):
    """No box: the same thread prompt streams from the backend's Converse loop."""
    monkeypatch.delenv('OPENCODE_BASE_URL', raising=False)

    async def fake_stream_turn(**kwargs):
        yield {'type': 'message.part.delta', 'properties': {'messageID': 'm1', 'delta': 'Standalone.'}}
        yield {'type': 'session.idle', 'properties': {}}

    monkeypatch.setattr(agent_box.bedrock_provider, 'stream_turn', fake_stream_turn)
    thread = client.post('/api/agent/threads', json={}).json()['thread']
    with client.stream('POST', f'/api/agent/threads/{thread["id"]}/messages',
                       json={'text': 'blink', 'provider': 'bedrock'}) as response:
        assert response.status_code == 200
        text = ''.join(response.iter_text())
    assert 'Standalone.' in text
    assert 'bridge.prompt_accepted' in text
    saved = client.get(f'/api/agent/threads/{thread["id"]}/messages').json()['messages']
    assert [item['role'] for item in saved] == ['user', 'assistant']


def test_shared_ingress_does_not_collapse_saved_thread_owners(monkeypatch):
    from backend.wireup.core.auth import create_access_token

    monkeypatch.setenv('WIREUP_ACCESS_TOKEN', 'ingress-secret-for-test')
    user_id = '12345678-1234-5678-1234-567812345678'
    jwt_token = create_access_token({'sub': user_id})
    request = Request({
        'type': 'http', 'method': 'GET', 'path': '/api/agent/threads',
        'headers': [
            (b'authorization', b'Bearer ingress-secret-for-test'),
            (b'x-user-token', jwt_token.encode()),
        ],
        'client': ('203.0.113.10', 4000), 'server': ('api.test', 443),
        'scheme': 'https', 'query_string': b'',
        'wireup.security': {'production': True},
    })
    assert agent_box.owner_key(request) == f'user:{user_id}'


def test_saved_opencode_and_bedrock_sessions_recover_their_tenant(client, store):
    import asyncio

    owner = 'user:12345678-1234-5678-1234-567812345678'

    async def seed_user():
        import uuid
        async with store() as db:
            db.add(User(id=uuid.UUID(owner.removeprefix('user:')), email='agent-owner@example.com', password_hash='x'))
            await db.commit()

    asyncio.run(seed_user())
    thread = asyncio.run(agent_threads.create_thread(owner, 'Tenant context'))
    asyncio.run(agent_threads.set_box_session(thread['id'], 'ses_tenant'))
    assert asyncio.run(agent_threads.owner_id_for_agent_session('ses_tenant')) == owner.removeprefix('user:')
    assert asyncio.run(agent_threads.owner_id_for_agent_session(thread['id'])) == owner.removeprefix('user:')
    assert asyncio.run(agent_threads.owner_id_for_agent_session(f"bedrock:{thread['id']}")) == owner.removeprefix('user:')
    assert asyncio.run(agent_threads.owner_id_for_agent_session('unknown-session')) is None
