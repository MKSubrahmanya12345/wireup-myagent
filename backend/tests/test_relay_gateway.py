"""One public port serves both the relay and the OpenCode API."""

import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from relay.app import create_app
from relay.catalog import FreeModel
from relay.failover import RelayEngine


def spec(model_id='big-pickle'):
    return FreeModel(id=model_id, provider='opencode', base_url='https://zen.test/v1',
                     model=model_id, api_key_env='OPENCODE_API_KEY')


def client_for(handler, *, upstream='http://box.local'):
    engine = RelayEngine([spec()], environ={'OPENCODE_API_KEY': 'k'})
    app = create_app(engine=engine, transport=httpx.MockTransport(handler), environ={'RELAY_TOKEN': ''})
    monkey = pytest.MonkeyPatch()
    if upstream:
        monkey.setenv('GATEWAY_UPSTREAM', upstream)
    else:
        monkey.delenv('GATEWAY_UPSTREAM', raising=False)
    client = TestClient(app)
    client._monkey = monkey  # keep the env patch alive for the test body
    return client


def test_opencode_routes_are_forwarded_with_method_body_and_query():
    seen = {}

    def handler(request):
        seen['method'] = request.method
        seen['path'] = request.url.path
        seen['query'] = dict(request.url.params)
        seen['body'] = json.loads(request.content)
        seen['auth'] = request.headers.get('authorization')
        return httpx.Response(200, json={'id': 'ses_1'})

    client = client_for(handler)
    try:
        response = client.post('/session?x=1', json={'title': 'Hi'}, headers={'authorization': 'Basic b3BlbmNvZGU6cHc='})
    finally:
        client._monkey.undo()

    assert response.status_code == 200
    assert response.json() == {'id': 'ses_1'}
    assert seen == {
        'method': 'POST',
        'path': '/session',
        'query': {'x': '1'},
        'body': {'title': 'Hi'},
        'auth': 'Basic b3BlbmNvZGU6cHc=',
    }


def test_the_event_stream_is_passed_through_unbuffered():
    def handler(request):
        assert request.url.path == '/event'
        return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                              content=b'data: {"type":"server.connected"}\n\n')

    client = client_for(handler)
    try:
        with client.stream('GET', '/event') as response:
            assert response.status_code == 200
            assert response.headers['content-type'].startswith('text/event-stream')
            text = ''.join(response.iter_text())
    finally:
        client._monkey.undo()

    assert 'server.connected' in text


def test_relay_paths_never_go_upstream():
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={'healthy': True})

    client = client_for(handler)
    try:
        assert client.get('/state').json()['rotation'] == ['big-pickle']
        assert client.get('/v1/models').json()['data'][0]['id'] == 'auto'
        health = client.get('/health').json()
        assert health['gateway'] == 'http://box.local'
        # /health is the one relay path allowed to touch OpenCode, and only to
        # answer "is the server inside this box alive?".
        assert seen == ['/global/health']
        # An unknown path under a relay prefix stays a relay 404, not a proxy.
        assert client.get('/v1/nope').status_code == 404
        assert seen == ['/global/health']
    finally:
        client._monkey.undo()


def test_a_favicon_probe_is_not_proxied_to_opencode():
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(401)

    client = client_for(handler)
    try:
        response = client.get('/favicon.ico')
    finally:
        client._monkey.undo()

    assert response.status_code == 204
    assert seen == []  # no meaningless basic-auth 401 in the box log


def test_without_an_upstream_unknown_paths_are_a_clear_404():
    client = client_for(lambda request: httpx.Response(200), upstream=None)
    try:
        response = client.get('/global/health')
    finally:
        client._monkey.undo()
    assert response.status_code == 404
    assert response.json()['error']['type'] == 'not_found'


def test_an_unreachable_box_is_a_502_not_a_hang(monkeypatch):
    def handler(request):
        raise httpx.ConnectError('connection refused', request=request)

    client = client_for(handler)
    monkeypatch.setenv('GATEWAY_READY_TIMEOUT', '0.3')
    try:
        response = client.get('/global/health')
    finally:
        client._monkey.undo()
    assert response.status_code == 502
    assert response.json()['error']['type'] == 'upstream_unreachable'


def test_hop_by_hop_and_encoding_headers_are_not_forwarded():
    seen = {}

    def handler(request):
        seen['headers'] = dict(request.headers)
        return httpx.Response(200, json={}, headers={'connection': 'keep-alive', 'x-opencode-version': '1.19.5'})

    client = client_for(handler)
    try:
        response = client.get('/config')
    finally:
        client._monkey.undo()

    # The browser-facing Host is replaced with the upstream's own, not forwarded.
    assert seen['headers']['host'] == 'box.local'
    assert seen['headers']['accept-encoding'] == 'identity'
    assert response.headers['x-opencode-version'] == '1.19.5'
    assert 'connection' not in {key.lower() for key in response.headers}


def test_a_booting_box_is_waited_for_instead_of_returning_502(monkeypatch):
    """The deploy log this came from: the relay binds $PORT ~10 s before
    `opencode serve` finishes booting, so the first real request must wait."""
    calls = {'count': 0}

    def handler(request):
        calls['count'] += 1
        if calls['count'] < 3:
            raise httpx.ConnectError('connection refused', request=request)
        return httpx.Response(200, json={'healthy': True})

    client = client_for(handler)
    monkeypatch.setenv('GATEWAY_READY_TIMEOUT', '5')
    try:
        response = client.get('/global/health')
    finally:
        client._monkey.undo()

    assert response.status_code == 200
    assert calls['count'] == 3


def test_the_wait_is_bounded_and_says_what_is_wrong(monkeypatch):
    def handler(request):
        raise httpx.ConnectError('connection refused', request=request)

    client = client_for(handler)
    monkeypatch.setenv('GATEWAY_READY_TIMEOUT', '0.3')
    try:
        response = client.get('/global/health')
    finally:
        client._monkey.undo()

    assert response.status_code == 502
    detail = response.json()['error']
    assert detail['type'] == 'upstream_unreachable'
    # The message has to point at the actual cause, not just "failed".
    assert 'OPENCODE_API_KEY' in detail['message']
    assert 'not answering' in detail['message']


def test_a_head_probe_fails_fast_so_host_checks_stay_honest(monkeypatch):
    def handler(request):
        raise httpx.ConnectError('connection refused', request=request)

    client = client_for(handler)
    monkeypatch.setenv('GATEWAY_READY_TIMEOUT', '30')
    started = time.monotonic()
    try:
        response = client.head('/')
    finally:
        client._monkey.undo()

    assert response.status_code == 502
    assert time.monotonic() - started < 5


def test_health_reports_whether_opencode_inside_the_box_is_alive():
    def handler(request):
        assert request.url.path == '/global/health'
        return httpx.Response(401, json={'error': 'auth required'})  # alive, needs the password

    client = client_for(handler)
    try:
        body = client.get('/health').json()
    finally:
        client._monkey.undo()

    assert body['opencode'] == {'configured': True, 'reachable': True, 'status': 401}


def test_health_says_so_when_opencode_is_down():
    def handler(request):
        raise httpx.ConnectError('refused', request=request)

    client = client_for(handler)
    try:
        body = client.get('/health').json()
    finally:
        client._monkey.undo()

    assert body['opencode']['reachable'] is False
    assert 'error' in body['opencode']


def test_after_opencode_answered_a_crash_fails_fast(monkeypatch):
    """Waiting 25 s is only for the boot race; a dead server must 502 at once."""

    state = {'alive': False}

    def handler(request):
        if state['alive']:
            return httpx.Response(200, json={'healthy': True})
        raise httpx.ConnectError('connection refused', request=request)

    client = client_for(handler)
    monkeypatch.setenv('GATEWAY_READY_TIMEOUT', '30')
    try:
        state['alive'] = True
        assert client.get('/global/health').status_code == 200  # it answered once

        state['alive'] = False
        started = time.monotonic()
        response = client.get('/global/health')
        elapsed = time.monotonic() - started
    finally:
        client._monkey.undo()

    assert response.status_code == 502
    assert elapsed < 5, f'a dead OpenCode should not be waited for ({elapsed:.1f}s)'
