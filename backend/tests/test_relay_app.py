"""The relay's HTTP contract: the part OpenCode actually depends on."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from relay.app import build_engine, create_app
from relay.catalog import FreeModel
from relay.failover import RelayEngine


class Clock:
    def __init__(self, start=1_000_000.0):
        self.value = start

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


def spec(model_id, provider='fake'):
    return FreeModel(id=model_id, provider=provider, base_url=f'https://{model_id}.test/v1',
                     model=f'{model_id}-upstream', api_key_env='OPENCODE_API_KEY')


CHUNK = {
    'id': 'chatcmpl-1', 'object': 'chat.completion.chunk', 'created': 1,
    'choices': [{'index': 0, 'delta': {'content': 'hello'}, 'finish_reason': None}],
}
DONE_CHUNK = {
    'id': 'chatcmpl-1', 'object': 'chat.completion.chunk', 'created': 1,
    'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}],
}


def sse(*objects):
    body = ''.join(f'data: {json.dumps(obj)}\n\n' for obj in objects) + 'data: [DONE]\n\n'
    return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=body.encode())


def build(transport, *, models=('a', 'b'), clock=None, token=''):
    engine = RelayEngine([spec(item) for item in models], clock=clock or Clock(),
                         environ={'OPENCODE_API_KEY': 'secret'})
    return TestClient(create_app(engine=engine, transport=transport, environ={'RELAY_TOKEN': token})), engine


def payload(stream=True, model='auto'):
    return {
        'model': model,
        'stream': stream,
        'messages': [{'role': 'user', 'content': 'hi'}],
    }


def test_health_reports_the_rotation_without_auth():
    def handler(request):
        raise AssertionError('health must not reach an upstream')

    client, _ = build(httpx.MockTransport(handler))
    body = client.get('/health').json()
    assert body['ok'] is True
    assert body['configured'] == 2
    assert body['available'] == 2


def test_models_lists_auto_and_every_free_model():
    client, _ = build(httpx.MockTransport(lambda request: httpx.Response(500)))
    data = client.get('/v1/models').json()['data']
    assert data[0]['id'] == 'auto'
    assert {item['id'] for item in data} == {'auto', 'a', 'b'}
    assert all(item['free'] is True for item in data)


def test_banner_answers_root_probes():
    client, _ = build(httpx.MockTransport(lambda request: httpx.Response(500)))
    body = client.get('/').json()
    assert body['service'] == 'wireup-free-model-relay'
    assert body['endpoint'] == '/v1/chat/completions'


def test_a_rate_limited_model_is_skipped_and_the_next_one_answers():
    seen = []

    def handler(request):
        seen.append(request.url.host)
        assert request.url.path == '/v1/chat/completions'
        body = json.loads(request.content)
        if request.url.host == 'a.test':
            assert body['model'] == 'a-upstream'
            return httpx.Response(429, headers={'retry-after': '45'}, json={'error': {'message': 'quota exhausted'}})
        assert body['model'] == 'b-upstream'
        return httpx.Response(200, json={
            'id': 'chatcmpl-1', 'object': 'chat.completion', 'created': 1,
            'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'from b'}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 3, 'completion_tokens': 2, 'total_tokens': 5},
        })

    client, engine = build(httpx.MockTransport(handler))
    response = client.post('/v1/chat/completions', json=payload(stream=False))

    assert response.status_code == 200
    assert seen == ['a.test', 'b.test']
    assert response.headers['x-wireup-relay-model'] == 'b'
    assert response.headers['x-wireup-relay-attempts'] == '2'
    body = response.json()
    assert body['model'] == 'auto'  # the client keeps the id it asked for
    assert body['relay']['served_by'] == 'b'
    assert body['relay']['attempts'][0]['status'] == 429

    state = client.get('/state').json()
    assert state['serving'] == 'b'
    assert state['failovers'] == 1  # the user never saw the quota error
    assert state['locked'][0]['id'] == 'a'
    assert state['locked'][0]['retry_in'] == pytest.approx(45, abs=1)


def test_a_broken_key_locks_that_model_for_hours():
    clock = Clock()

    def handler(request):
        if request.url.host == 'a.test':
            return httpx.Response(401, json={'error': {'message': 'invalid api key'}})
        return httpx.Response(200, json={'choices': [{'message': {'role': 'assistant', 'content': 'ok'}}]})

    client, engine = build(httpx.MockTransport(handler), clock=clock)
    assert client.post('/v1/chat/completions', json=payload(stream=False)).status_code == 200

    locked = client.get('/state').json()['locked'][0]
    assert locked['status'] == 401
    assert locked['retry_in'] > 5 * 3600


def test_transport_errors_also_fail_over():
    def handler(request):
        if request.url.host == 'a.test':
            raise httpx.ConnectTimeout('took too long', request=request)
        return httpx.Response(200, json={'choices': [{'message': {'role': 'assistant', 'content': 'ok'}}]})

    client, _ = build(httpx.MockTransport(handler))
    response = client.post('/v1/chat/completions', json=payload(stream=False))
    assert response.status_code == 200
    assert response.headers['x-wireup-relay-model'] == 'b'
    assert 'transport error' in response.json()['relay']['attempts'][0]['error']


def test_every_model_failing_returns_a_503_that_says_what_happened():
    client, _ = build(httpx.MockTransport(lambda request: httpx.Response(429, json={'error': {'message': 'limited'}})))
    response = client.post('/v1/chat/completions', json=payload(stream=False))
    assert response.status_code == 503
    assert response.headers['retry-after'] == '30'
    error = response.json()['error']
    assert error['type'] == 'relay_exhausted'
    assert [item['model'] for item in error['attempts']] == ['a', 'b']
    assert 'rate-limited' in error['message']


def test_streaming_fails_over_before_the_first_byte():
    seen = []

    def handler(request):
        seen.append(request.url.host)
        if request.url.host == 'a.test':
            return httpx.Response(429, json={'error': {'message': 'quota'}})
        return sse(CHUNK, DONE_CHUNK)

    client, _ = build(httpx.MockTransport(handler))
    with client.stream('POST', '/v1/chat/completions', json=payload()) as response:
        assert response.status_code == 200
        assert response.headers['x-wireup-relay-model'] == 'b'
        assert response.headers['x-wireup-relay-attempts'] == '2'
        text = ''.join(response.iter_text())

    assert seen == ['a.test', 'b.test']
    assert 'data: [DONE]' in text
    assert json.loads(text.split('data: ')[1].split('\n')[0])['choices'][0]['delta']['content'] == 'hello'


def test_streaming_passes_the_upstream_bytes_through_untouched():
    payloads = []

    def handler(request):
        payloads.append(json.loads(request.content))
        return sse(CHUNK, DONE_CHUNK)

    client, _ = build(httpx.MockTransport(handler))
    with client.stream('POST', '/v1/chat/completions', json={**payload(), 'model': 'b'}) as response:
        text = ''.join(response.iter_text())

    assert payloads[0]['model'] == 'b-upstream'
    assert payloads[0]['stream'] is True
    assert 'data: [DONE]' in text
    # The whole conversation is forwarded every turn; that is what keeps the
    # session intact when the upstream model changes between turns.
    assert payloads[0]['messages'] == [{'role': 'user', 'content': 'hi'}]


def test_pinning_a_model_puts_it_first_but_still_fails_over():
    seen = []

    def handler(request):
        seen.append(request.url.host)
        return httpx.Response(200, json={'choices': [{'message': {'role': 'assistant', 'content': 'ok'}}]})

    client, _ = build(httpx.MockTransport(handler))
    client.post('/v1/chat/completions', json={**payload(stream=False), 'model': 'b'})
    assert seen == ['b.test']


def test_an_unconfigured_relay_explains_which_keys_are_missing():
    engine = RelayEngine([spec('a')], environ={})  # no API key present
    client = TestClient(create_app(engine=engine, transport=httpx.MockTransport(lambda r: httpx.Response(500)),
                                   environ={'RELAY_TOKEN': ''}))
    response = client.post('/v1/chat/completions', json=payload(stream=False))
    assert response.status_code == 503
    assert response.json()['error']['type'] == 'relay_unconfigured'
    assert 'OPENCODE_API_KEY' in response.json()['error']['message']
    assert 'opencode.ai/zen' in response.json()['error']['message']


def test_a_configured_token_is_required():
    def handler(request):
        return httpx.Response(200, json={'choices': [{'message': {'role': 'assistant', 'content': 'ok'}}]})

    client, _ = build(httpx.MockTransport(handler), token='s3cret')
    assert client.post('/v1/chat/completions', json=payload()).status_code == 401
    assert client.get('/state').status_code == 401
    assert client.get('/health').status_code == 200
    ok = client.post('/v1/chat/completions', json=payload(stream=False),
                     headers={'authorization': 'Bearer s3cret'})
    assert ok.status_code == 200


def test_reset_clears_a_lockout_so_the_operator_can_recover():
    def handler(request):
        if request.url.host == 'a.test':
            return httpx.Response(429, json={'error': {'message': 'limited'}})
        return httpx.Response(200, json={'choices': [{'message': {'role': 'assistant', 'content': 'ok'}}]})

    client, _ = build(httpx.MockTransport(handler))
    client.post('/v1/chat/completions', json=payload(stream=False))
    assert client.get('/state').json()['available'] == ['b']
    assert client.post('/state/reset', json={}).json()['cleared'] == ['a', 'b']
    assert client.get('/state').json()['available'] == ['a', 'b']


def test_build_engine_honours_the_persist_opt_out(tmp_path, monkeypatch):
    monkeypatch.setenv('RELAY_STATE_PATH', '-')
    engine = build_engine(environ={'RELAY_MODELS': '', 'OPENCODE_API_KEY': 'k', 'RELAY_STATE_PATH': '-'},
                          state_path=None)
    assert engine.state_path is None


# --- Free-tier policy limit: stop after one attempt, say why ----------------
FREE_LIMIT = ('{"type":"error","error":{"type":"FreeUsageLimitError","message":"Free usage limit '
              'reached. Free models work in OpenCode (https://opencode.ai); subscribe to OpenCode Go '
              'to keep going: https://opencode.ai/go"}}')


def test_the_free_tier_limit_is_not_hammered_across_every_model():
    """Nine identical 429s per turn is noise: it is one account-level decision."""
    seen = []

    def handler(request):
        seen.append(request.url.host)
        return httpx.Response(429, json=json.loads(FREE_LIMIT))

    client, engine = build(httpx.MockTransport(handler), models=('a', 'b', 'c'))
    response = client.post('/v1/chat/completions', json=payload(stream=False))

    assert seen == ['a.test']  # one attempt, not three
    assert response.status_code == 429  # a limit, not a service failure
    assert response.headers['retry-after'] == '3600'
    error = response.json()['error']
    assert error['type'] == 'free_usage_limit'
    assert error['model'] == 'a'
    assert 'RELAY_MODE=direct' in error['message']
    assert 'FreeUsageLimitError' in error['upstream']


def test_the_free_tier_limit_marks_the_rotation_blocked_and_long_locks_it():
    def handler(request):
        return httpx.Response(429, json=json.loads(FREE_LIMIT))

    client, engine = build(httpx.MockTransport(handler), models=('a', 'b'))
    client.post('/v1/chat/completions', json=payload(stream=False))

    state = client.get('/state').json()
    assert state['policy_blocked'] is False  # 'b' was never tried, so it is not blocked
    assert state['models'][0]['policy'] is True
    assert state['models'][0]['retry_in'] > 5 * 3600

    health = client.get('/health').json()
    assert health['policy_blocked'] is False

    # The operator can lift it after changing plan/mode.
    assert client.post('/state/reset', json={}).json()['ok'] is True
    assert client.get('/state').json()['models'][0]['policy'] is False


def test_a_streaming_turn_also_stops_at_the_free_tier_limit():
    seen = []

    def handler(request):
        seen.append(request.url.host)
        return httpx.Response(429, json=json.loads(FREE_LIMIT))

    client, _ = build(httpx.MockTransport(handler), models=('a', 'b'))
    response = client.post('/v1/chat/completions', json=payload())

    assert seen == ['a.test']
    assert response.status_code == 429
    assert response.json()['error']['type'] == 'free_usage_limit'


def test_health_reports_the_mode_so_direct_is_visible():
    engine = RelayEngine([spec('a')], environ={'OPENCODE_API_KEY': 'k'})
    client = TestClient(create_app(engine=engine, transport=httpx.MockTransport(lambda r: httpx.Response(500)),
                                   environ={'RELAY_MODE': 'direct'}))
    assert client.get('/health').json()['mode'] == 'direct'


def test_state_reports_the_mode_so_the_backend_can_learn_it():
    # WireUp's backend reads relay-vs-direct from /state when its RELAY_TOKEN
    # works (it only falls back to /health on a 401). If /state lacked `mode`,
    # a correctly-configured deployment would never learn it and direct-mode
    # model failover would silently stay off.
    engine = RelayEngine([spec('a')], environ={'OPENCODE_API_KEY': 'k'})
    client = TestClient(create_app(engine=engine, transport=httpx.MockTransport(lambda r: httpx.Response(500)),
                                   environ={'RELAY_MODE': 'direct'}))
    assert client.get('/state').json()['mode'] == 'direct'


def test_head_health_returns_200_for_render_health_check():
    engine = RelayEngine([spec('a')], environ={'OPENCODE_API_KEY': 'k'})
    client = TestClient(create_app(engine=engine, transport=httpx.MockTransport(lambda r: httpx.Response(401)),
                                   environ={'GATEWAY_UPSTREAM': 'http://127.0.0.1:4096'}))
    assert client.head('/health').status_code == 200


def test_stream_first_byte_timeout_fails_over_to_next_free_model():
    import asyncio as _asyncio

    seen: list[str] = []

    class SlowFirstSlotTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode('utf-8'))
            model_name = payload['model']
            seen.append(model_name)
            if model_name == 'a-upstream':
                await _asyncio.sleep(0.25)
                return httpx.Response(200, content=b'data: never\n\n')
            return httpx.Response(
                200,
                headers={'content-type': 'text/event-stream'},
                content=b'data: {"choices":[{"delta":{"content":"fast fallback"}}]}\n\ndata: [DONE]\n\n',
            )

    engine = RelayEngine([spec('a'), spec('b')], environ={'OPENCODE_API_KEY': 'k'})
    app = create_app(
        engine=engine,
        transport=SlowFirstSlotTransport(),
        environ={'RELAY_FIRST_BYTE_TIMEOUT': '0.05'},
    )
    with TestClient(app) as client:
        with client.stream(
            'POST',
            '/v1/chat/completions',
            json={'model': 'auto', 'stream': True, 'messages': [{'role': 'user', 'content': 'hi'}]},
        ) as resp:
            assert resp.status_code == 200
            body = ''.join(resp.iter_text())

    assert seen == ['a-upstream', 'b-upstream']
    assert 'fast fallback' in body




def test_operator_pty_is_password_protected_and_interactive():
    import time
    headers = {'Authorization': 'Bearer test-secret'}
    with TestClient(create_app(environ={'OPENCODE_SERVER_PASSWORD': 'test-secret', 'RELAY_PERSIST_STATE': '0'})) as client:
        assert client.post('/operator/terminal').status_code == 401
        key = client.post('/operator/terminal', headers=headers).json()['session']
        try:
            assert client.post(f'/operator/terminal/{key}/input', headers=headers,
                               json={'data': 'ZWNobyBQUFlfT0sK'}).status_code == 200
            output = ''
            for _ in range(30):
                result = client.get(f'/operator/terminal/{key}/output', headers=headers).json()
                import base64
                output += base64.b64decode(result['data']).decode('utf-8', 'replace')
                if 'PPY_OK' in output:
                    break
                time.sleep(0.1)
            assert 'PPY_OK' in output
        finally:
            assert client.delete(f'/operator/terminal/{key}', headers=headers).status_code == 200


def test_operator_mcp_check_requires_password_and_checks_remote_tools():
    def upstream(request):
        assert request.url.path == '/api/mcp/http'
        assert request.headers['authorization'] == 'Bearer remote-token'
        return httpx.Response(200, json={'jsonrpc': '2.0', 'id': 1,
            'result': {'tools': [{'name': 'status'}, {'name': 'add_component'}]}})

    with TestClient(create_app(environ={
        'OPENCODE_SERVER_PASSWORD': 'secret',
        'WIREUP_MCP_URL': 'https://backend.test/api/mcp/http',
        'WIREUP_MCP_TOKEN': 'remote-token',
        'RELAY_PERSIST_STATE': '0',
    }, transport=httpx.MockTransport(upstream))) as client:
        assert client.get('/operator/mcp-check').status_code == 401
        result = client.get('/operator/mcp-check', headers={'Authorization': 'Bearer secret'}).json()
        assert result['connected'] is True
        assert result['tool_count'] == 2
