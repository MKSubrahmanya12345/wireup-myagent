"""Free-tier policy errors must not be re-paid on every OpenCode retry.

OpenCode's free models are an account-level allowance for the OpenCode client
itself. When the relay hits it, OpenCode retries the 429 a few times; each retry
used to open another upstream request that could sit for the whole 35s
first-byte timeout before returning the same answer. The relay now remembers
the decision briefly and answers those retries locally.
"""

import httpx
from fastapi.testclient import TestClient

from relay.app import create_app
from relay.catalog import FreeModel
from relay.failover import RelayEngine

PAYLOAD = {'model': 'auto', 'messages': [{'role': 'user', 'content': 'hi'}]}


def _client(handler, **extra_env):
    spec = FreeModel(id='a', provider='fake', base_url='https://a.test/v1',
                     model='a-upstream', api_key_env='OPENCODE_API_KEY')
    engine = RelayEngine([spec], environ={'OPENCODE_API_KEY': 'secret'})
    environ = {'RELAY_TOKEN': '', **extra_env}
    return TestClient(create_app(engine=engine, transport=httpx.MockTransport(handler), environ=environ))


def _free_limit_handler(hits):
    def handler(request):
        hits.append(str(request.url))
        return httpx.Response(429, json={
            'error': {'type': 'FreeUsageLimitError', 'message': 'Free usage limit reached.'},
        })
    return handler


def test_a_second_attempt_does_not_reach_the_upstream():
    hits = []
    client = _client(_free_limit_handler(hits))

    first = client.post('/v1/chat/completions', json=PAYLOAD)
    assert first.status_code == 429
    assert first.json()['error']['type'] == 'free_usage_limit'
    assert len(hits) == 1

    second = client.post('/v1/chat/completions', json=PAYLOAD)
    assert second.status_code == 429
    assert second.headers['x-wireup-relay-fastfail'] == '1'
    assert second.json()['error']['type'] == 'free_usage_limit'
    assert len(hits) == 1
    assert client.get('/health').json()['policy_fastfail'] is True


def test_streaming_policy_errors_arm_the_same_guard():
    hits = []
    client = _client(_free_limit_handler(hits))

    first = client.post('/v1/chat/completions', json={**PAYLOAD, 'stream': True})
    assert first.status_code == 429
    assert len(hits) == 1

    second = client.post('/v1/chat/completions', json={**PAYLOAD, 'stream': True})
    assert second.headers.get('x-wireup-relay-fastfail') == '1'
    assert len(hits) == 1


def test_state_reset_lets_the_next_attempt_reach_the_upstream_again():
    hits = []
    client = _client(_free_limit_handler(hits))

    client.post('/v1/chat/completions', json=PAYLOAD)
    assert len(hits) == 1
    assert client.get('/health').json()['policy_fastfail'] is True

    assert client.post('/state/reset', json={}).json()['ok'] is True
    assert client.get('/health').json()['policy_fastfail'] is False
    # The model is still in its 6h policy cooldown, but the degraded "forced
    # retry" slot means the request reaches the upstream instead of the guard.
    client.post('/v1/chat/completions', json=PAYLOAD)
    assert len(hits) == 2


def test_fastfail_can_be_disabled():
    hits = []
    client = _client(_free_limit_handler(hits), RELAY_POLICY_FASTFAIL_SECONDS='0')

    assert client.post('/v1/chat/completions', json=PAYLOAD).status_code == 429
    assert client.post('/v1/chat/completions', json=PAYLOAD).status_code == 429
    assert len(hits) == 2
    assert client.get('/health').json()['policy_fastfail'] is False
