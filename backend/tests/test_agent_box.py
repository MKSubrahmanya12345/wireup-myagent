"""The browser-facing bridge to the OpenCode agent box."""

import json
import uuid
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

import backend.wireup.agent.agent_box as agent_box
import backend.wireup.agent.agent_latency as agent_latency
import backend.wireup.accounts.hardware_auth as hardware_auth
import backend.wireup.agent.mcp_http as mcp_http
from backend.app import create_app
from backend.wireup.core.auth import create_access_token

BOX = 'http://box.local'


@pytest.fixture()
def client():
    with TestClient(create_app(api_key='test')) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def fresh_bridge_state(monkeypatch):
    """Pooled clients, caches and the relay's 401 memory are process-wide."""

    def clear():
        agent_box._clients.clear()
        agent_box._recoveries.clear()
        agent_box._state_denied = None
        agent_box._invalidate_status_cache()
        agent_latency.reset()
        mcp_http.clear_owner_cache()

    monkeypatch.delenv('AGENT_STATUS_CACHE_SECONDS', raising=False)
    clear()
    yield
    clear()


@pytest.fixture()
def wired(monkeypatch):
    """Point the bridge at a fake box reached through a MockTransport handler."""

    def install(handler):
        def factory(base_url=None, **kwargs):
            kwargs.pop('timeout', None)
            return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=base_url or BOX)

        monkeypatch.setattr(agent_box, '_new_client', factory)
        monkeypatch.setenv('OPENCODE_BASE_URL', BOX)
        monkeypatch.setenv('OPENCODE_SERVER_PASSWORD', 'boxpass')

    return install


def sse_body(*events):
    return ''.join(f'data: {json.dumps(event)}\n\n' for event in events).encode() + b': keep-alive\n\n'


def test_status_explains_an_unconfigured_box(client, monkeypatch):
    monkeypatch.delenv('OPENCODE_BASE_URL', raising=False)
    body = client.get('/api/agent/status').json()
    assert body['configured'] is False
    assert 'OPENCODE_BASE_URL' in body['error']


def test_status_resolves_authorization_jwt_when_agent_dependency_calls_auth_directly(client, monkeypatch):
    """The status route must resolve the bearer JWT without requiring X-User-Token."""
    monkeypatch.setenv('JWT_SECRET_KEY', 'test-agent-status-jwt-secret-which-is-long-enough')
    monkeypatch.delenv('WIREUP_ACCESS_TOKEN', raising=False)
    monkeypatch.delenv('WIREUP_MCP_TOKEN', raising=False)
    monkeypatch.delenv('WIREUP_DEPLOYMENT', raising=False)
    monkeypatch.delenv('OPENCODE_BASE_URL', raising=False)
    user_id = uuid.uuid4()
    token = create_access_token(data={'sub': str(user_id)})

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def execute(self, _statement):
            return SimpleNamespace(scalar_one_or_none=lambda: SimpleNamespace(id=user_id, is_active=True))

    monkeypatch.setattr(hardware_auth, 'AsyncSessionLocal', lambda: Session())
    response = client.get('/api/agent/status', headers={'Authorization': f'Bearer {token}'})
    assert response.status_code == 200, response.text
    assert response.json()['configured'] is False


def test_sessions_are_refused_with_an_actionable_message(client, monkeypatch):
    monkeypatch.delenv('OPENCODE_BASE_URL', raising=False)
    response = client.get('/api/agent/sessions')
    assert response.status_code == 503
    assert 'OPENCODE_BASE_URL' in response.json()['detail']


def test_status_reports_box_health_and_the_serving_free_model(client, wired, monkeypatch):
    monkeypatch.setenv('RELAY_URL', 'http://relay.local')

    def handler(request):
        assert request.url.host in {'box.local', 'relay.local'}
        if request.url.host == 'box.local' and request.url.path == '/api/info':
            return httpx.Response(200, json={'data': {'version': '2.2.5', 'pid': 42}})
        if request.url.host == 'box.local' and request.url.path == '/api/config':
            return httpx.Response(200, json={'location': {}, 'data': [{'type': 'document', 'info': {'model': {'providerID': 'wireup-relay', 'model': 'auto'}}}]})
        if request.url.host == 'relay.local' and request.url.path == '/state':
            return httpx.Response(200, json={'serving': 'groq-gpt-oss-120b', 'available': ['groq-gpt-oss-120b']})
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    body = client.get('/api/agent/status').json()
    assert body['configured'] is True
    assert body['healthy'] is True
    assert body['version'] == '2.2.5'
    assert body['relay']['serving'] == 'groq-gpt-oss-120b'
    assert body['model'] == {'wireup-relay': 'auto'}


def test_status_degrades_instead_of_failing_when_the_box_is_asleep(client, wired):
    def handler(request):
        raise httpx.ConnectError('connection refused', request=request)

    wired(handler)
    body = client.get('/api/agent/status').json()
    assert body['configured'] is True
    assert body['healthy'] is False
    assert 'unreachable' in body['error']


def test_sessions_are_summarised_for_the_panel(client, wired):
    def handler(request):
        assert request.url.path == '/api/session'
        return httpx.Response(200, json={'data': [
            {'id': 'ses_1', 'title': 'Blinky', 'time': {'created': 1, 'updated': 9}},
            {'id': 'ses_2', 'title': None, 'time': {'created': 2, 'updated': 8}},
        ], 'cursor': {}})

    wired(handler)
    sessions = client.get('/api/agent/sessions?limit=1').json()['sessions']
    assert len(sessions) == 1
    assert sessions[0] == {'id': 'ses_1', 'title': 'Blinky', 'created': 1, 'updated': 9, 'model': None}


def test_creating_a_session_passes_the_title_through(client, wired):
    seen = {}

    def handler(request):
        seen['method'] = request.method
        seen['body'] = json.loads(request.content)
        return httpx.Response(200, json={'data': {'id': 'ses_new', 'title': 'New'}})

    wired(handler)
    session = client.post('/api/agent/sessions', json={'title': 'New'}).json()['session']
    assert seen == {'method': 'POST', 'body': {'title': 'New'}}
    assert session['id'] == 'ses_new'


def test_v2_transcript_response_envelope_is_unwrapped(client, wired):
    def handler(request):
        assert request.method == 'GET'
        assert request.url.path == '/api/session/ses_mine/context'
        return httpx.Response(200, json={'data': [{'info': {'id': 'msg-1'}, 'parts': []}]})

    wired(handler)
    body = client.get('/api/agent/sessions/ses_mine/messages?limit=12').json()
    assert body == {'session_id': 'ses_mine', 'messages': [{'info': {'id': 'msg-1'}, 'parts': []}]}


def test_prompt_streams_only_this_sessions_events_and_stops_on_idle(client, wired):
    posts = []

    def handler(request):
        if request.url.path == '/api/event':
            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=sse_body(
                {'type': 'server.connected', 'data': {}},
                {'type': 'session.synthetic', 'data': {'content': 'unscoped must not leak'}},
                {'type': 'session.text.delta', 'data': {
                    'sessionID': 'ses_other', 'assistantMessageID': 'msg_other', 'ordinal': 0, 'delta': 'nope'}},
                {'type': 'session.text.delta', 'data': {
                    'sessionID': 'ses_mine', 'assistantMessageID': 'msg_mine', 'ordinal': 0, 'delta': 'Hello'}},
                {'type': 'session.execution.succeeded', 'data': {'sessionID': 'ses_mine'}},
            ))
        if request.url.path == '/api/session/ses_mine/prompt':
            posts.append(json.loads(request.content))
            return httpx.Response(204)
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    with client.stream('POST', '/api/agent/sessions/ses_mine/messages', json={'text': 'hi'}) as response:
        assert response.status_code == 200
        assert response.headers['content-type'].startswith('text/event-stream')
        text = ''.join(response.iter_text())

    assert posts == [{'text': 'hi', 'delivery': 'steer'}]
    assert 'event: bridge.prompt_accepted' in text
    assert 'Hello' in text
    assert 'nope' not in text
    assert 'unscoped must not leak' not in text
    assert 'session.idle' in text
    assert text.rstrip().split('event: ')[-1].startswith('session.idle')  # ends at idle, not at EOF


def test_a_pinned_free_model_is_forwarded_to_the_box(client, wired):
    posts = []

    def handler(request):
        if request.url.path == '/api/event':
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  content=sse_body({'type': 'session.idle', 'properties': {'sessionID': 'ses_mine'}}))
        posts.append((request.url.path, json.loads(request.content)))
        return httpx.Response(204)

    wired(handler)
    with client.stream('POST', '/api/agent/sessions/ses_mine/messages',
                       json={'text': 'hi', 'model': 'cerebras-gpt-oss-120b'}) as response:
        list(response.iter_text())

    assert posts[0] == ('/api/session/ses_mine/model', {
        'model': {'providerID': 'wireup-relay', 'id': 'cerebras-gpt-oss-120b'},
    })
    assert posts[1] == ('/api/session/ses_mine/prompt', {'text': 'hi', 'delivery': 'steer'})


def test_auto_does_not_pin_a_model(client, wired):
    posts = []

    def handler(request):
        if request.url.path == '/api/event':
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  content=sse_body({'type': 'session.idle', 'properties': {'sessionID': 'ses_mine'}}))
        posts.append((request.url.path, json.loads(request.content)))
        return httpx.Response(204)

    wired(handler)
    with client.stream('POST', '/api/agent/sessions/ses_mine/messages',
                       json={'text': 'hi', 'model': 'auto'}) as response:
        list(response.iter_text())

    assert posts == [('/api/session/ses_mine/prompt', {'text': 'hi', 'delivery': 'steer'})]


def test_a_rejected_prompt_becomes_a_readable_bridge_error(client, wired):
    def handler(request):
        if request.url.path == '/api/event':
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  content=sse_body({'type': 'server.connected', 'properties': {}}))
        return httpx.Response(400, json={'error': 'unknown model'})

    wired(handler)
    with client.stream('POST', '/api/agent/sessions/ses_mine/messages', json={'text': 'hi'}) as response:
        text = ''.join(response.iter_text())

    assert 'bridge.error' in text
    assert 'unknown model' in text


def test_prompt_http_405_from_v2_endpoint_is_reported_with_the_response_body(client, wired):
    seen = {}

    def handler(request):
        if request.url.path == '/api/event':
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  content=sse_body({'type': 'server.connected', 'data': {}}))
        seen['method'] = request.method
        seen['path'] = request.url.path
        seen['body'] = json.loads(request.content)
        return httpx.Response(405, text='Method Not Allowed')

    wired(handler)
    with client.stream('POST', '/api/agent/sessions/ses_mine/messages', json={'text': 'hi'}) as response:
        text = ''.join(response.iter_text())

    assert seen == {
        'method': 'POST',
        'path': '/api/session/ses_mine/prompt',
        'body': {'text': 'hi', 'delivery': 'steer'},
    }
    assert 'HTTP 405' in text
    assert 'Method Not Allowed' in text


def test_cloudflare_challenge_on_event_stream_is_actionable_not_raw_html(client, wired):
    challenge = '<!doctype html><title>Just a moment...</title><div>cf-chl</div>'

    def handler(request):
        if request.url.path == '/api/event':
            return httpx.Response(
                429, text=challenge,
                headers={'content-type': 'text/html', 'server': 'cloudflare', 'cf-ray': 'test-ray-123'},
            )
        raise AssertionError(f'prompt should not be sent without its event stream: {request.url}')

    wired(handler)
    with client.stream('POST', '/api/agent/sessions/ses_mine/messages', json={'text': 'hi'}) as response:
        text = ''.join(response.iter_text())

    assert 'Cloudflare browser challenge' in text
    assert 'test-ray-123' in text
    assert 'Just a moment' not in text


def test_abort_is_proxied(client, wired):
    seen = {}

    def handler(request):
        seen['path'] = request.url.path
        return httpx.Response(200, json={'ok': True})

    wired(handler)
    assert client.post('/api/agent/sessions/ses_mine/abort').json()['ok'] is True
    assert seen['path'] == '/api/session/ses_mine/interrupt'


def test_the_relay_state_defaults_to_the_box_origin(client, wired, monkeypatch):
    """Without RELAY_URL the relay is the box's own port — one web service."""
    monkeypatch.delenv('RELAY_URL', raising=False)
    seen = {}

    def handler(request):
        seen['host'] = request.url.host
        seen.setdefault('paths', []).append(request.url.path)
        if request.url.path == '/api/info':
            return httpx.Response(200, json={'data': {'version': '2.2.5', 'pid': 42}})
        if request.url.path == '/api/config':
            return httpx.Response(200, json={'location': {}, 'data': []})
        return httpx.Response(200, json={'serving': 'big-pickle', 'available': ['big-pickle']})

    wired(handler)
    body = client.get('/api/agent/status').json()
    assert body['relay']['serving'] == 'big-pickle'
    assert seen['host'] == 'box.local'                      # no second service
    assert '/state' in seen['paths'] and '/api/config' in seen['paths']


def test_resetting_models_reaches_the_relay(client, wired, monkeypatch):
    monkeypatch.setenv('RELAY_URL', 'http://relay.local')
    monkeypatch.setenv('RELAY_TOKEN', 'relay-token')
    seen = {}

    def handler(request):
        seen['path'] = request.url.path
        seen['auth'] = request.headers.get('authorization')
        return httpx.Response(200, json={'ok': True, 'cleared': ['a']})

    wired(handler)
    body = client.post('/api/agent/models/reset', json={}).json()
    assert body['cleared'] == ['a']
    assert seen == {'path': '/state/reset', 'auth': 'Bearer relay-token'}


def test_a_lost_session_is_reported_without_inventing_one(client, wired):
    """A free box restarts without a disk, so an old session id 404s.

    The bridge says so and stops there: creating a session on a page load would
    cost a round trip and leave an empty session nobody prompted.
    """

    def handler(request):
        if request.url.path == '/api/session/ses_gone/context':
            return httpx.Response(404, json={'error': 'session not found'})
        if request.url.path == '/api/session' and request.method == 'POST':
            raise AssertionError('a lost transcript must not create a session')
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    body = client.get('/api/agent/sessions/ses_gone/messages').json()
    assert body['session_id'] is None
    assert body['replaced_from'] == 'ses_gone'
    assert body['messages'] == []


def test_a_prompt_on_a_lost_session_continues_in_a_new_one(client, wired):
    posted = []

    def handler(request):
        if request.url.path == '/api/event':
            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=sse_body(
                {'type': 'message.part.delta', 'properties': {'sessionID': 'ses_gone', 'delta': 'lost'}},
                {'type': 'message.part.delta', 'properties': {'sessionID': 'ses_fresh', 'delta': 'recovered'}},
                {'type': 'session.idle', 'properties': {'sessionID': 'ses_fresh'}},
            ))
        if request.url.path == '/api/session' and request.method == 'POST':
            return httpx.Response(200, json={'data': {'id': 'ses_fresh'}})
        if request.url.path.endswith('/prompt'):
            posted.append(request.url.path)
            if 'ses_gone' in request.url.path:
                return httpx.Response(404, json={'error': 'session not found'})
            return httpx.Response(204)
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    with client.stream('POST', '/api/agent/sessions/ses_gone/messages', json={'text': 'hi'}) as response:
        text = ''.join(response.iter_text())

    assert 'event: bridge.session_replaced' in text
    assert 'ses_fresh' in text
    assert 'bridge.error' not in text
    assert 'recovered' in text
    assert 'lost' not in text  # the dead session's events are not shown
    assert posted == ['/api/session/ses_gone/prompt', '/api/session/ses_fresh/prompt']


def test_a_prompt_still_reports_a_real_rejection(client, wired):
    def handler(request):
        if request.url.path == '/api/event':
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  content=sse_body({'type': 'server.connected', 'properties': {}}))
        if request.url.path == '/api/session' and request.method == 'POST':
            raise AssertionError('a 400 is not a lost session; do not create one')
        return httpx.Response(400, json={'error': 'unknown model'})

    wired(handler)
    with client.stream('POST', '/api/agent/sessions/ses_mine/messages', json={'text': 'hi'}) as response:
        text = ''.join(response.iter_text())

    assert 'bridge.error' in text
    assert 'unknown model' in text


def test_aborting_a_lost_session_is_not_an_error(client, wired):
    def handler(request):
        return httpx.Response(404, json={'error': 'session not found'})

    wired(handler)
    body = client.post('/api/agent/sessions/ses_gone/abort').json()
    assert body['ok'] is True
    assert body['expired'] is True


def test_a_relay_without_our_token_still_shows_counts(client, wired, monkeypatch):
    """401 from /state used to blank the panel; /health is public."""

    monkeypatch.setenv('RELAY_URL', 'http://relay.local')
    monkeypatch.delenv('RELAY_TOKEN', raising=False)

    def handler(request):
        if request.url.host == 'relay.local' and request.url.path == '/state':
            return httpx.Response(401, json={'detail': 'Relay requires a bearer token.'})
        if request.url.host == 'relay.local' and request.url.path == '/health':
            return httpx.Response(200, json={'configured': 9, 'available': 9, 'serving': 'big-pickle',
                                             'policy_blocked': False, 'mode': 'direct'})
        if request.url.path == '/api/info':
            return httpx.Response(200, json={'data': {'version': '2.2.5', 'pid': 42}})
        if request.url.path == '/api/config':
            return httpx.Response(200, json={'location': {}, 'data': []})
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    relay = client.get('/api/agent/status').json()['relay']
    assert relay['partial'] is True
    assert relay['configured_count'] == 9
    assert relay['available_count'] == 9
    assert relay['serving'] == 'big-pickle'
    assert relay['mode'] == 'direct'
    assert 'RELAY_TOKEN' in relay['warning']
    assert 'error' not in relay


def test_status_explains_cloudflare_challenge_from_relay(client, wired, monkeypatch):
    monkeypatch.setenv('RELAY_URL', 'http://relay.local')

    def handler(request):
        if request.url.host == 'box.local' and request.url.path == '/api/info':
            return httpx.Response(200, json={'data': {'version': '2.2.5', 'pid': 42}})
        if request.url.host == 'box.local' and request.url.path == '/api/config':
            return httpx.Response(200, json={'location': {}, 'data': []})
        if request.url.host == 'relay.local' and request.url.path == '/state':
            return httpx.Response(
                429,
                text='<!doctype html><title>Just a moment...</title><div>cf-chl</div>',
                headers={'server': 'cloudflare', 'cf-ray': 'relay-status-ray'},
            )
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    relay = client.get('/api/agent/status').json()['relay']
    assert 'Cloudflare browser challenge' in relay['error']
    assert 'relay-status-ray' in relay['error']
    assert 'Just a moment' not in relay['error']


def test_the_status_poll_asks_the_box_and_relay_sequentially(client, wired, monkeypatch):
    """A single status poll checks each endpoint once without an edge burst."""

    monkeypatch.delenv('RELAY_URL', raising=False)
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path == '/api/info':
            return httpx.Response(200, json={'data': {'version': '2.2.5', 'pid': 42}})
        if request.url.path == '/api/config':
            return httpx.Response(200, json={'location': {}, 'data': [{'type': 'document', 'info': {'model': {'providerID': 'wireup-relay', 'model': 'auto'}}}]})
        if request.url.path == '/state':
            return httpx.Response(200, json={'serving': 'a', 'available': ['a']})
        if request.url.path == '/health':
            raise AssertionError('a 200 from /state leaves no reason to ask /health')
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    body = client.get('/api/agent/status').json()
    assert body['relay']['serving'] == 'a'
    assert sorted(seen) == ['/api/config', '/api/info', '/state']


def test_a_refused_state_token_is_not_retried_on_every_poll(client, wired, monkeypatch):
    monkeypatch.setenv('RELAY_URL', 'http://relay.local')
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.host == 'relay.local' and request.url.path == '/state':
            return httpx.Response(401, json={'detail': 'Relay requires a bearer token.'})
        if request.url.host == 'relay.local' and request.url.path == '/health':
            return httpx.Response(200, json={'configured': 9, 'available': 9, 'serving': 'a', 'mode': 'direct'})
        if request.url.path == '/api/info':
            return httpx.Response(200, json={'data': {'version': '2.2.5', 'pid': 42}})
        if request.url.path == '/api/config':
            return httpx.Response(200, json={'location': {}, 'data': []})
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    assert client.get('/api/agent/status').json()['relay']['partial'] is True
    assert client.get('/api/agent/status').json()['relay']['available_count'] == 9
    # One 401 total, then the counts come straight from /health.
    assert seen.count('/state') == 1
    assert seen.count('/health') == 2


def test_a_lost_session_pair_is_remembered_for_the_prompt_that_follows(client, wired):
    """A page load 404s, then the prompt on the same dead id arrives: one creation."""

    created = []
    posted = []

    def handler(request):
        if request.url.path == '/api/session' and request.method == 'POST':
            created.append(1)
            return httpx.Response(200, json={'data': {'id': f'ses_new{len(created)}'}})
        if request.url.path.endswith('/prompt'):
            posted.append(request.url.path)
            if 'ses_gone' in request.url.path:
                return httpx.Response(404, json={'error': 'session not found'})
            return httpx.Response(204)
        if request.url.path == '/api/event':
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  content=sse_body({'type': 'session.idle', 'properties': {'sessionID': 'ses_new1'}}))
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    agent_box._recoveries.clear()
    # A creation from an earlier recovery is reused, not repeated.
    agent_box._recoveries['ses_gone'] = ('ses_known', agent_box.time.time())

    with client.stream('POST', '/api/agent/sessions/ses_gone/messages', json={'text': 'hi'}) as response:
        text = ''.join(response.iter_text())

    assert created == []
    assert 'ses_known' in text
    assert posted == ['/api/session/ses_gone/prompt', '/api/session/ses_known/prompt']


def test_opencode_jsonc_registers_all_free_catalog_models_and_allows_wireup_mcp():
    import pathlib
    import re

    repo_root = pathlib.Path(__file__).resolve().parents[2]
    catalog_path = repo_root / 'relay' / 'models.json'
    if not catalog_path.is_file():
        pytest.skip('The free-model catalog is not bundled in this checkout.')
    catalog = json.loads(catalog_path.read_text(encoding='utf-8'))
    raw_jsonc = (repo_root / 'deployment' / 'agent-box' / 'opencode.jsonc').read_text(encoding='utf-8')
    stripped = re.sub(r'^\s*//.*$', '', raw_jsonc, flags=re.MULTILINE)
    opencode_cfg = json.loads(stripped)
    dockerfile = (repo_root / 'deployment' / 'agent-box' / 'Dockerfile').read_text(encoding='utf-8')
    installer = (repo_root / 'deployment' / 'agent-box' / 'install-opencode.sh').read_text(encoding='utf-8')

    assert 'ARG OPENCODE_VERSION=2.2.5' in dockerfile
    assert 'SHA256SUMS' in installer and 'sha256sum' in installer
    declared_models = opencode_cfg['provider']['wireup-relay']['models']
    assert 'auto' in declared_models
    for item in catalog:
        assert item['id'] in declared_models, f"missing {item['id']} in deployment/agent-box/opencode.jsonc"
    assert opencode_cfg['permission'].get('wireup_*') == 'allow'
    # OpenCode 2.x uses direct server keys and includes session metadata on
    # remote MCP calls; the old 1.x `mcp.servers` shape is not tenant-safe.
    assert opencode_cfg['mcp']['wireup']['type'] == 'remote'
    assert opencode_cfg['mcp']['wireup']['url'] == '{env:WIREUP_MCP_URL}'
    # Native OpenCode tools are allowed so the build agent can write all the
    # code, and subagents are allowed for disjoint scopes. Circuit mutations
    # stay serialized by the build agent because WireUp state is per session.
    permission = opencode_cfg['permission']
    assert permission.get('*') == 'allow'
    assert permission.get('task') == 'allow'
    assert {'action': 'subagent', 'resource': '*', 'effect': 'allow'} in opencode_cfg['permissions']
    for native in ('bash', 'edit', 'webfetch', 'websearch', 'question', 'doom_loop'):
        assert permission.get(native) == 'allow', native
    assert 'ask' not in permission.values()


def test_free_tier_limit_retry_aborts_session_and_emits_bridge_error(client, wired):
    aborted = []

    def handler(request):
        if request.url.path == '/api/session/ses_stuck/prompt':
            return httpx.Response(204)
        if request.url.path == '/api/session/ses_stuck/interrupt':
            aborted.append(request.url.path)
            return httpx.Response(200, json=True)
        if request.url.path == '/api/event':
            return httpx.Response(
                200,
                headers={'content-type': 'text/event-stream'},
                content=sse_body({
                    'type': 'session.status',
                    'properties': {
                        'sessionID': 'ses_stuck',
                        'status': {
                            'type': 'retry',
                            'attempt': 1,
                            'message': 'Free usage exceeded for big-pickle.',
                            'action': {'reason': 'free_tier_limit', 'provider': 'wireup-relay'},
                            'next': int((agent_box.time.time() + 18000) * 1000),
                        },
                    },
                }),
            )
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    agent_box._last_relay_mode = 'relay'
    with client.stream('POST', '/api/agent/sessions/ses_stuck/messages', json={'text': 'hello'}) as response:
        frames = ''.join(response.iter_text())

    assert aborted == ['/api/session/ses_stuck/interrupt']
    assert 'event: bridge.error' in frames
    assert 'RELAY_MODE=direct' in frames


def test_direct_mode_uses_opencode_provider_and_fails_over_on_retry(client, wired, monkeypatch):
    monkeypatch.delenv('RELAY_PROVIDER_ID', raising=False)
    agent_box._last_relay_mode = 'direct'
    prompt_bodies = []
    model_selections = []
    aborts = []

    def handler(request):
        if request.url.path == '/api/session/ses_direct/model':
            model_selections.append(json.loads(request.content.decode('utf-8')))
            return httpx.Response(204)
        if request.url.path == '/api/session/ses_direct/prompt':
            prompt_bodies.append(json.loads(request.content.decode('utf-8')))
            return httpx.Response(204)
        if request.url.path == '/api/session/ses_direct/interrupt':
            aborts.append(1)
            return httpx.Response(200, json=True)
        if request.url.path == '/api/event':
            return httpx.Response(
                200,
                headers={'content-type': 'text/event-stream'},
                content=sse_body(
                    {
                        'type': 'session.status',
                        'properties': {
                            'sessionID': 'ses_direct',
                            'status': {
                                'type': 'retry',
                                'attempt': 1,
                                'message': 'Rate limit on big-pickle',
                                'next': int((agent_box.time.time() + 60) * 1000),
                            },
                        },
                    },
                    {'type': 'session.idle', 'properties': {'sessionID': 'ses_direct'}},
                    {
                        'type': 'message.part.delta',
                        'properties': {
                            'sessionID': 'ses_direct',
                            'messageID': 'm_ok',
                            'field': 'text',
                            'delta': 'Answered via fallback!',
                        },
                    },
                    {'type': 'session.idle', 'properties': {'sessionID': 'ses_direct'}},
                ),
            )
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    with client.stream('POST', '/api/agent/sessions/ses_direct/messages', json={'text': 'hi', 'model': 'auto'}) as resp:
        streamed = ''.join(resp.iter_text())

    assert len(aborts) == 1
    assert len(prompt_bodies) == 2
    assert all(body == {'text': 'hi', 'delivery': 'steer'} for body in prompt_bodies)
    assert model_selections[0] == {
        'model': {'providerID': 'opencode', 'id': 'nemotron-3.5-lightning-free'},
    }
    assert 'Answered via fallback!' in streamed

    # Explicit non-auto model in direct mode targets built-in 'opencode' provider
    prompt_bodies.clear()
    model_selections.clear()
    with client.stream(
        'POST',
        '/api/agent/sessions/ses_direct/messages',
        json={'text': 'hi', 'model': 'glm-5.3-flash-free'},
    ) as resp2:
        _ = ''.join(resp2.iter_text())
    assert model_selections[0] == {
        'model': {'providerID': 'opencode', 'id': 'glm-5.3-flash-free'},
    }
    agent_box._last_relay_mode = None


def test_direct_mode_free_tier_limit_switches_to_the_next_free_model(client, wired, monkeypatch):
    """The logged failure: direct-mode big-pickle hits "Free usage limit
    reached" and the turn used to die instead of failing over."""
    monkeypatch.delenv('RELAY_PROVIDER_ID', raising=False)
    agent_box._last_relay_mode = 'direct'
    prompt_bodies = []
    model_selections = []

    def handler(request):
        if request.url.path == '/api/session/ses_free/model':
            model_selections.append(json.loads(request.content.decode('utf-8')))
            return httpx.Response(204)
        if request.url.path == '/api/session/ses_free/prompt':
            prompt_bodies.append(json.loads(request.content.decode('utf-8')))
            return httpx.Response(204)
        if request.url.path == '/api/session/ses_free/interrupt':
            return httpx.Response(200, json=True)
        if request.url.path == '/api/event':
            return httpx.Response(
                200,
                headers={'content-type': 'text/event-stream'},
                content=sse_body(
                    {
                        'type': 'session.status',
                        'properties': {
                            'sessionID': 'ses_free',
                            'status': {
                                'type': 'retry',
                                'attempt': 1,
                                'message': 'Free usage limit reached. Free models work in OpenCode; subscribe to OpenCode Go to keep going.',
                                'action': {'reason': 'free_tier_limit', 'provider': 'opencode'},
                                'next': int((agent_box.time.time() + 18000) * 1000),
                            },
                        },
                    },
                    {'type': 'session.idle', 'properties': {'sessionID': 'ses_free'}},
                    {
                        'type': 'message.part.delta',
                        'properties': {
                            'sessionID': 'ses_free',
                            'messageID': 'm_ok',
                            'field': 'text',
                            'delta': 'Answered after the switch!',
                        },
                    },
                    {'type': 'session.idle', 'properties': {'sessionID': 'ses_free'}},
                ),
            )
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    try:
        with client.stream('POST', '/api/agent/sessions/ses_free/messages', json={'text': 'hi', 'model': 'auto'}) as resp:
            streamed = ''.join(resp.iter_text())
    finally:
        agent_box._last_relay_mode = None

    assert len(prompt_bodies) == 2
    assert all(body == {'text': 'hi', 'delivery': 'steer'} for body in prompt_bodies)
    assert model_selections == [{
        'model': {'providerID': 'opencode', 'id': 'nemotron-3.5-lightning-free'},
    }]
    assert 'Switching to nemotron-3.5-lightning-free' in streamed
    assert 'Answered after the switch!' in streamed
    assert 'bridge.error' not in streamed


def test_direct_mode_free_limit_stops_after_one_switch_when_the_cap_is_shared(client, wired, monkeypatch):
    """Production logs: big-pickle, nemotron, glm, deepseek... every free model
    answered "Free usage limit reached" (the cap is shared across models).
    Cycling the whole catalog only burns ~30s; one switch, then fail fast."""
    monkeypatch.delenv('RELAY_PROVIDER_ID', raising=False)
    agent_box._last_relay_mode = 'direct'
    prompt_bodies = []
    model_selections = []

    def free_limit(session_id):
        return {
            'type': 'session.status',
            'properties': {
                'sessionID': session_id,
                'status': {
                    'type': 'retry',
                    'attempt': 1,
                    'message': 'Free usage limit reached. Free models work in OpenCode; subscribe to OpenCode Go to keep going.',
                    'action': {'reason': 'free_tier_limit', 'provider': 'opencode'},
                    'next': int((agent_box.time.time() + 18000) * 1000),
                },
            },
        }

    def handler(request):
        if request.url.path == '/api/session/ses_shared/model':
            model_selections.append(json.loads(request.content.decode('utf-8')))
            return httpx.Response(204)
        if request.url.path == '/api/session/ses_shared/prompt':
            prompt_bodies.append(json.loads(request.content.decode('utf-8')))
            return httpx.Response(204)
        if request.url.path == '/api/session/ses_shared/interrupt':
            return httpx.Response(200, json=True)
        if request.url.path == '/api/event':
            return httpx.Response(
                200,
                headers={'content-type': 'text/event-stream'},
                content=sse_body(
                    free_limit('ses_shared'),
                    {'type': 'session.idle', 'properties': {'sessionID': 'ses_shared'}},
                    free_limit('ses_shared'),
                    {'type': 'session.idle', 'properties': {'sessionID': 'ses_shared'}},
                ),
            )
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    try:
        with client.stream('POST', '/api/agent/sessions/ses_shared/messages', json={'text': 'hi', 'model': 'auto'}) as resp:
            streamed = ''.join(resp.iter_text())
    finally:
        agent_box._last_relay_mode = None

    # Original attempt + exactly one switch; no catalog-wide hammering.
    assert len(prompt_bodies) == 2
    assert model_selections == [{
        'model': {'providerID': 'opencode', 'id': 'nemotron-3.5-lightning-free'},
    }]
    assert 'event: bridge.error' in streamed
    assert 'quota' in streamed


def test_direct_mode_free_limit_session_error_also_switches_model(client, wired, monkeypatch):
    monkeypatch.delenv('RELAY_PROVIDER_ID', raising=False)
    agent_box._last_relay_mode = 'direct'
    prompt_bodies = []
    model_selections = []

    def handler(request):
        if request.url.path == '/api/session/ses_free_err/model':
            model_selections.append(json.loads(request.content.decode('utf-8')))
            return httpx.Response(204)
        if request.url.path == '/api/session/ses_free_err/prompt':
            prompt_bodies.append(json.loads(request.content.decode('utf-8')))
            return httpx.Response(204)
        if request.url.path == '/api/session/ses_free_err/interrupt':
            return httpx.Response(200, json=True)
        if request.url.path == '/api/event':
            return httpx.Response(
                200,
                headers={'content-type': 'text/event-stream'},
                content=sse_body(
                    {
                        'type': 'session.error',
                        'properties': {
                            'sessionID': 'ses_free_err',
                            'error': {
                                'name': 'AI_APICallError',
                                'data': {'message': 'Free usage limit reached. Free models work in OpenCode (https://opencode.ai).'},
                            },
                        },
                    },
                    {'type': 'session.idle', 'properties': {'sessionID': 'ses_free_err'}},
                    {
                        'type': 'message.part.delta',
                        'properties': {
                            'sessionID': 'ses_free_err',
                            'messageID': 'm_ok',
                            'field': 'text',
                            'delta': 'Recovered.',
                        },
                    },
                    {'type': 'session.idle', 'properties': {'sessionID': 'ses_free_err'}},
                ),
            )
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    try:
        with client.stream('POST', '/api/agent/sessions/ses_free_err/messages', json={'text': 'hi', 'model': 'auto'}) as resp:
            streamed = ''.join(resp.iter_text())
    finally:
        agent_box._last_relay_mode = None

    assert len(prompt_bodies) == 2
    assert model_selections == [{
        'model': {'providerID': 'opencode', 'id': 'nemotron-3.5-lightning-free'},
    }]
    assert 'Recovered.' in streamed


def test_disconnected_wireup_mcp_auto_reconnects_before_prompt(client, wired, monkeypatch):
    monkeypatch.setenv('AGENT_BOX_AUTO_CONNECT_MCP', '1')
    agent_box._mcp_verified_at = 0.0
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.url.path == '/api/mcp' and request.method == 'GET':
            return httpx.Response(200, json={
                'location': {'directory': '/app'},
                'data': [{'name': 'wireup', 'status': 'failed', 'error': 'HTTP 502 while waking'}],
            })
        if request.url.path == '/api/experimental/mcp/wireup/connect' and request.method == 'POST':
            return httpx.Response(204)
        if request.url.path == '/api/session/ses_mcp/prompt':
            return httpx.Response(204)
        if request.url.path == '/api/event':
            return httpx.Response(
                200,
                headers={'content-type': 'text/event-stream'},
                content=sse_body({'type': 'session.idle', 'properties': {'sessionID': 'ses_mcp'}}),
            )
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    with client.stream('POST', '/api/agent/sessions/ses_mcp/messages', json={'text': 'check tools'}) as resp:
        _ = ''.join(resp.iter_text())

    assert ('GET', '/api/mcp') in calls
    assert ('POST', '/api/experimental/mcp/wireup/connect') in calls
    assert calls.index(('POST', '/api/experimental/mcp/wireup/connect')) < calls.index(('POST', '/api/session/ses_mcp/prompt'))


def test_nested_opencode_session_error_is_extracted_and_ends_stream(client, wired):
    captured = {'text': '', 'tools': [], 'model': 'auto', 'error': None}
    err_event = {
        'type': 'session.error',
        'properties': {
            'sessionID': 'ses_err',
            'error': {
                'name': 'ProviderModelNotFoundError',
                'data': {'message': 'Model not found: wireup-relay/nemotron-3.5-lightning-free.'},
            },
        },
    }
    agent_box._collect(err_event, captured)
    assert captured['error'] == 'Model not found: wireup-relay/nemotron-3.5-lightning-free.'

    def handler(request):
        if request.url.path == '/api/session/ses_err/prompt':
            return httpx.Response(204)
        if request.url.path == '/api/event':
            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=sse_body(err_event))
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    with client.stream('POST', '/api/agent/sessions/ses_err/messages', json={'text': 'hi'}) as resp:
        text = ''.join(resp.iter_text())
    assert 'ProviderModelNotFoundError' in text



def test_status_reports_how_bedrock_is_served(client, monkeypatch):
    """via=standalone with no box; via=opencode once OPENCODE_BASE_URL exists."""
    monkeypatch.delenv('OPENCODE_BASE_URL', raising=False)
    body = client.get('/api/agent/status').json()
    assert body['bedrock']['via'] == 'standalone'
    assert client.get('/api/agent/bedrock/status').json()['via'] == 'standalone'

    monkeypatch.setenv('OPENCODE_BASE_URL', BOX)
    monkeypatch.setenv('OPENCODE_SERVER_PASSWORD', 'boxpass')
    body = client.get('/api/agent/status').json()
    assert body['bedrock']['via'] == 'opencode'
    assert client.get('/api/agent/bedrock/status').json()['via'] == 'opencode'


def test_opencode_prompt_text_attaches_project_context(client):
    """Project prompts carry only the project context, not a routing script."""
    text = agent_box._opencode_prompt_text(agent_box.Prompt(text='Build a stock tracker', project_id='p1'))
    assert 'Active WireUp project_id: p1' in text
    assert 'wireup_select_project' in text
    assert 'software-only' not in text
    assert 'do NOT call' not in text
    # No project id → the clean user text, no routing header.
    assert agent_box._opencode_prompt_text(agent_box.Prompt(text='hi')) == 'hi'


def test_repeat_failure_limit_defaults_to_and_is_capped_at_15(monkeypatch):
    monkeypatch.delenv('AGENT_REPEAT_FAILURE_LIMIT', raising=False)
    assert agent_box._repeat_failure_limit() == 15
    monkeypatch.setenv('AGENT_REPEAT_FAILURE_LIMIT', '99')
    assert agent_box._repeat_failure_limit() == 15
    monkeypatch.setenv('AGENT_REPEAT_FAILURE_LIMIT', '4')
    assert agent_box._repeat_failure_limit() == 4


def test_repeat_failure_guard_counts_identical_tool_errors_only():
    guard = agent_box.RepeatFailureGuard(limit=3)

    def failure(name, message):
        return {'type': 'message.part.updated', 'properties': {'part': {
            'type': 'tool', 'tool': name, 'state': {'status': 'error', 'error': {'message': message}}}}}

    # Two different failures never add up to a trip.
    assert guard.observe(failure('bash', 'command not found: arduino-cli')) is None
    assert guard.observe(failure('bash', 'permission denied')) is None
    assert guard.observe(failure('connect_wire', 'pin 8 is not on this board')) is None
    assert guard.observe(failure('bash', 'command not found: arduino-cli')) is None
    # A completed call is not a failure.
    assert guard.observe({'type': 'message.part.updated', 'properties': {'part': {
        'type': 'tool', 'tool': 'bash', 'state': {'status': 'completed'}}}}) is None

    message = guard.observe(failure('bash', 'command not found: arduino-cli'))
    assert message is not None
    assert '`bash` failed 3 times' in message
    assert 'arduino-cli' in message


def test_a_turn_that_keeps_failing_the_same_tool_is_aborted_and_reported(client, wired, monkeypatch):
    monkeypatch.setenv('AGENT_REPEAT_FAILURE_LIMIT', '3')
    aborted = []

    def handler(request):
        if request.url.path == '/api/session/ses_loop/prompt':
            return httpx.Response(204)
        if request.url.path == '/api/session/ses_loop/interrupt':
            aborted.append(request.url.path)
            return httpx.Response(200, json=True)
        if request.url.path == '/api/event':
            broken = {'type': 'message.part.updated', 'properties': {'sessionID': 'ses_loop', 'part': {
                'id': 'part1', 'type': 'tool', 'tool': 'bash',
                'state': {'status': 'error', 'error': {'message': 'command not found: arduino-cli'}}}}}
            return httpx.Response(
                200,
                headers={'content-type': 'text/event-stream'},
                content=sse_body(
                    broken,
                    # Same tool, same failure: this loop used to run until the
                    # turn ceiling instead of telling anyone.
                    {'type': 'message.part.updated', 'properties': {'sessionID': 'ses_loop', 'part': {
                        'id': 'part1', 'type': 'tool', 'tool': 'bash',
                        'state': {'status': 'error', 'error': {'message': 'command not found: arduino-cli'}}}}},
                    {'type': 'message.part.updated', 'properties': {'sessionID': 'ses_loop', 'part': {
                        'id': 'part1', 'type': 'tool', 'tool': 'bash',
                        'state': {'status': 'error', 'error': {'message': 'command not found: arduino-cli'}}}}},
                    {'type': 'session.idle', 'properties': {'sessionID': 'ses_loop'}},
                ),
            )
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    with client.stream('POST', '/api/agent/sessions/ses_loop/messages', json={'text': 'run it'}) as response:
        frames = ''.join(response.iter_text())

    assert aborted == ['/api/session/ses_loop/interrupt']
    payloads = [json.loads(line[6:]) for line in frames.splitlines() if line.startswith('data: ')]
    errors = [item['properties']['message'] for item in payloads if item.get('type') == 'bridge.error']
    assert errors and '`bash` failed 3 times' in errors[0]
    # The failing calls are still shown, so the user can see what broke.
    assert any(item.get('type') == 'message.part.updated' for item in payloads)


def test_mcp_reconnect_accepts_named_server_map(monkeypatch):
    monkeypatch.setenv('AGENT_BOX_AUTO_CONNECT_MCP', '1')
    agent_box._mcp_verified_at = 0.0
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == '/api/mcp':
            return httpx.Response(200, json={'wireup': {'status': 'failed'}})
        return httpx.Response(204)

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url='https://box.test') as box:
            await agent_box._ensure_mcp_connected(box)

    import asyncio
    asyncio.run(check())
    assert '/api/experimental/mcp/wireup/connect' in calls


def test_status_is_not_cached_by_default(client, wired, monkeypatch):
    monkeypatch.delenv('AGENT_STATUS_CACHE_SECONDS', raising=False)
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path == '/api/info':
            return httpx.Response(200, json={'data': {'version': '2.2.5'}})
        if request.url.path == '/api/config':
            return httpx.Response(200, json={'data': []})
        if request.url.path == '/state':
            return httpx.Response(200, json={'serving': 'a', 'available': ['a']})
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    assert client.get('/api/agent/status').status_code == 200
    assert client.get('/api/agent/status').status_code == 200
    assert seen.count('/api/info') == 2


def test_status_cache_is_opt_in_and_keeps_one_poll_sequential(client, wired, monkeypatch):
    """A cached poll costs zero cross-service probes, without changing order."""
    monkeypatch.setenv('AGENT_STATUS_CACHE_SECONDS', '30')
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path == '/api/info':
            return httpx.Response(200, json={'data': {'version': '2.2.5'}})
        if request.url.path == '/api/config':
            return httpx.Response(200, json={'data': []})
        if request.url.path == '/state':
            return httpx.Response(200, json={'serving': 'a', 'available': ['a']})
        raise AssertionError(f'unexpected {request.url}')

    wired(handler)
    first = client.get('/api/agent/status').json()
    assert 'cached' not in first
    assert sorted(seen) == ['/api/config', '/api/info', '/state']

    second = client.get('/api/agent/status').json()
    assert second['cached'] is True
    assert second['healthy'] == first['healthy']
    assert seen == ['/api/info', '/api/config', '/state']  # no extra probes
