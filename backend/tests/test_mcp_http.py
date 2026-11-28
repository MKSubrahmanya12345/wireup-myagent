"""MCP over HTTP: the transport a remote agent box uses to reach WireUp."""

import asyncio

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.wireup.agent.mcp_routes import require_local_or_token
from backend.wireup.agent.mcp_tools import TOOL_DEFINITIONS

ENDPOINT = '/api/mcp/http'


def rpc(method, params=None, message_id=1):
    body = {'jsonrpc': '2.0', 'id': message_id, 'method': method}
    if params is not None:
        body['params'] = params
    return body


@pytest.fixture()
def client():
    with TestClient(create_app(api_key='test')) as test_client:
        yield test_client


def test_initialize_issues_a_session_id(client):
    response = client.post(ENDPOINT, json=rpc('initialize', {'protocolVersion': '2025-06-18'}))
    assert response.status_code == 200
    result = response.json()['result']
    assert result['serverInfo']['name'] == 'wireup'
    assert result['protocolVersion'] == '2025-06-18'
    assert result['capabilities']['tools']['listChanged'] is False
    assert result['instructions'].startswith('WireUp provides MCP tools')
    assert response.headers['mcp-session-id'].startswith('mcp-')


def test_tools_list_matches_the_stdio_catalog(client):
    response = client.post(ENDPOINT, json=rpc('tools/list'))
    tools = response.json()['result']['tools']
    assert len(tools) == len(TOOL_DEFINITIONS)
    assert {tool['name'] for tool in tools} == {tool['name'] for tool in TOOL_DEFINITIONS}


def test_tool_call_runs_in_process(client):
    response = client.post(ENDPOINT, json=rpc('tools/call', {
        'name': 'calculator', 'arguments': {'expression': '6*7'},
    }))
    result = response.json()['result']
    assert result['isError'] is False
    assert result['structuredContent'] == {'expression': '6*7', 'result': 42}


@pytest.mark.parametrize('meta_key', ['ai.opencode/sessionID', 'sessionID', 'session_id'])
def test_opencode_session_context_is_forwarded_to_tenant_resolver(client, monkeypatch, meta_key):
    import backend.wireup.agent.mcp_http as mcp_http

    seen = []

    async def dispatch(name, arguments, session_id=None):
        seen.append(session_id)
        return {'ok': True, 'result': {'session_id': session_id}}

    monkeypatch.setattr(mcp_http, 'dispatch', dispatch)
    response = client.post(ENDPOINT, json=rpc('tools/call', {
        'name': 'wireup_status', 'arguments': {}, '_meta': {meta_key: 'ses_user_bound'},
    }), headers={'mcp-session-id': 'mcp-transport-only'})

    assert response.status_code == 200
    assert seen == ['ses_user_bound']
    assert response.json()['result']['structuredContent'] == {'session_id': 'ses_user_bound'}


def test_tool_errors_are_agent_readable_data_not_transport_failures(client):
    response = client.post(ENDPOINT, json=rpc('tools/call', {'name': 'read_project', 'arguments': {}}))
    assert response.status_code == 200
    result = response.json()['result']
    assert result['isError'] is True
    assert 'select or create a project' in result['content'][0]['text'].lower()


def test_unknown_tool_is_reported_as_an_error_result(client):
    response = client.post(ENDPOINT, json=rpc('tools/call', {'name': 'nope', 'arguments': {}}))
    assert response.status_code == 200
    assert response.json()['result']['isError'] is True


def test_notifications_get_202_and_no_body(client):
    response = client.post(ENDPOINT, json={'jsonrpc': '2.0', 'method': 'notifications/initialized'})
    assert response.status_code == 202
    assert not response.content


def test_a_batch_is_answered_with_a_batch(client):
    response = client.post(ENDPOINT, json=[rpc('ping', message_id=1), rpc('tools/list', message_id=2)])
    assert response.status_code == 200
    payload = response.json()
    assert isinstance(payload, list)
    assert payload[0]['result'] == {}
    assert len(payload[1]['result']['tools']) == len(TOOL_DEFINITIONS)


def test_an_invalid_body_is_a_json_rpc_parse_error(client):
    response = client.post(ENDPOINT, content=b'{not json', headers={'content-type': 'application/json'})
    assert response.status_code == 400
    assert response.json()['error']['code'] == -32700


def test_get_is_refused_because_this_server_pushes_nothing(client):
    response = client.get(ENDPOINT)
    assert response.status_code == 405
    assert 'POST' in response.headers['allow']


def test_delete_closes_the_session(client):
    response = client.delete(ENDPOINT, headers={'mcp-session-id': 'mcp-abc'})
    assert response.status_code == 200
    assert response.json()['closed'] == 'mcp-abc'


def test_only_explicit_read_only_tools_are_parallelizable():
    from backend.wireup.agent.mcp_http import READ_ONLY_TOOLS, is_parallel_read

    assert 'read_project' in READ_ONLY_TOOLS
    assert 'calculator' in READ_ONLY_TOOLS
    for blocked in ('add_component', 'compile_firmware', 'run_simulation',
                    'send_serial', 'read_serial', 'run_testbench',
                    'run_software_command', 'publish_hosted_app'):
        assert blocked not in READ_ONLY_TOOLS
        assert not is_parallel_read(rpc('tools/call', {'name': blocked, 'arguments': {}}))
    assert is_parallel_read(rpc('tools/call', {'name': 'read_project', 'arguments': {}}))
    assert not is_parallel_read(rpc('initialize', {}))


def test_batch_reads_overlap_but_mutations_are_barriers_and_order_is_kept(client, monkeypatch):
    import backend.wireup.agent.mcp_http as mcp_http

    monkeypatch.setenv('WIREUP_MCP_MAX_PARALLEL_TOOLS', '4')
    active = 0
    peak = 0
    events = []

    async def dispatch(name, arguments, session_id=None):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        events.append(('start', name))
        await asyncio.sleep(0.02 if name != 'add_component' else 0)
        if name == 'add_component':
            assert active == 1, 'a mutation must not overlap a read-only batch'
        events.append(('end', name))
        active -= 1
        return {'ok': True, 'result': {'tool': name}}

    monkeypatch.setattr(mcp_http, 'dispatch', dispatch)
    batch = [
        rpc('tools/call', {'name': 'read_project', 'arguments': {}}, 1),
        rpc('tools/call', {'name': 'calculator', 'arguments': {'expression': '1+1'}}, 2),
        rpc('tools/call', {'name': 'add_component', 'arguments': {'type': 'led'}}, 3),
        rpc('tools/call', {'name': 'search_components', 'arguments': {'query': 'led'}}, 4),
        rpc('tools/call', {'name': 'list_libraries', 'arguments': {}}, 5),
    ]

    response = client.post(ENDPOINT, json=batch)

    assert response.status_code == 200
    assert [item['id'] for item in response.json()] == [1, 2, 3, 4, 5]
    assert 2 <= peak <= 4
    assert events.index(('end', 'read_project')) < events.index(('start', 'add_component'))
    assert events.index(('end', 'add_component')) < events.index(('start', 'search_components'))


def test_batch_read_fanout_respects_the_configured_limit(client, monkeypatch):
    import backend.wireup.agent.mcp_http as mcp_http

    monkeypatch.setenv('WIREUP_MCP_MAX_PARALLEL_TOOLS', '2')
    active = 0
    peak = 0

    async def dispatch(name, arguments, session_id=None):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return {'ok': True, 'result': {'tool': name}}

    monkeypatch.setattr(mcp_http, 'dispatch', dispatch)
    names = ('status', 'list_projects', 'read_project', 'read_firmware', 'calculator')
    batch = [rpc('tools/call', {'name': name, 'arguments': {}}, i + 1)
             for i, name in enumerate(names)]

    response = client.post(ENDPOINT, json=batch)

    assert [item['id'] for item in response.json()] == [1, 2, 3, 4, 5]
    assert 2 <= peak <= 2


def test_status_resolves_the_same_owner_bound_runtime_as_dispatch(client, monkeypatch):
    import backend.wireup.agent.mcp_http as mcp_http
    import backend.wireup.agent.mcp_routes as mcp_routes

    seen = {}

    class Runtime:
        async def status(self):
            return {'backend': 'ok', 'tenantBound': True}

    def fake_get(session_id=None, owner_id=None):
        seen['key'] = (session_id, owner_id)
        return Runtime()

    async def fake_owner(session_id):
        return 'owner-123'

    monkeypatch.setattr(mcp_http, 'resolve_session_owner', fake_owner)
    monkeypatch.setattr(mcp_routes.registry, 'get', fake_get)

    response = client.get('/api/mcp/status', params={'session_id': 'ses_bound'})

    assert response.status_code == 200
    assert seen['key'] == ('ses_bound', 'owner-123')


def test_each_mcp_session_gets_an_isolated_tool_runtime(client):
    created = client.post(ENDPOINT, json=rpc('tools/call', {
        'name': 'create_project',
        'arguments': {'name': 'Remote box project', 'board': 'arduino-uno'},
    }), headers={'mcp-session-id': 'mcp-one'})
    assert created.json()['result']['isError'] is False

    other = client.post(ENDPOINT, json=rpc('tools/call', {'name': 'read_project', 'arguments': {}}),
                        headers={'mcp-session-id': 'mcp-two'})
    assert other.json()['result']['isError'] is True
    assert 'select or create a project' in other.json()['result']['content'][0]['text'].lower()

    same = client.post(ENDPOINT, json=rpc('tools/call', {'name': 'read_project', 'arguments': {}}),
                       headers={'mcp-session-id': 'mcp-one'})
    assert same.json()['result']['isError'] is False


class FakeClient:
    def __init__(self, host):
        self.host = host


class FakeRequest:
    def __init__(self, host='203.0.113.9', authorization=''):
        self.headers = {'authorization': authorization} if authorization else {}
        self.client = FakeClient(host)
        self.scope = {'type': 'http'}


def test_a_remote_caller_must_present_the_mcp_token(monkeypatch):
    monkeypatch.setenv('WIREUP_MCP_TOKEN', 'box-token')
    monkeypatch.delenv('WIREUP_ACCESS_TOKEN', raising=False)

    with pytest.raises(HTTPException) as denied:
        asyncio.run(require_local_or_token(FakeRequest()))
    assert denied.value.status_code == 403

    with pytest.raises(HTTPException):
        asyncio.run(require_local_or_token(FakeRequest(authorization='Bearer wrong')))

    assert asyncio.run(require_local_or_token(FakeRequest(authorization='Bearer box-token'))) is None


def test_the_access_token_is_accepted_when_no_mcp_token_is_set(monkeypatch):
    monkeypatch.delenv('WIREUP_MCP_TOKEN', raising=False)
    monkeypatch.setenv('WIREUP_ACCESS_TOKEN', 'ingress-token')
    assert asyncio.run(require_local_or_token(FakeRequest(authorization='Bearer ingress-token'))) is None
