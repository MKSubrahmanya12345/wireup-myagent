"""Latency telemetry, MCP owner caching, and the opt-in status cache.

These are the low-risk performance guards for the split Render deployment:
the remote MCP transport must not pay two database round trips per tool call,
and the status poll must not re-probe a sleeping box on every 5s frontend tick.
"""

import asyncio

import pytest
from fastapi.testclient import TestClient

import backend.wireup.agent.agent_latency as agent_latency
import backend.wireup.agent.agent_threads as agent_threads
import backend.wireup.agent.mcp_http as mcp_http
from backend.app import create_app


class _FakeRuntime:
    def __init__(self):
        self.calls = []

    async def dispatch(self, name, arguments):
        self.calls.append((name, arguments))
        return {'ok': True, 'tool': name}


class _FakeRegistry:
    def __init__(self):
        self.runtime = _FakeRuntime()
        self.owner_ids = []

    def get(self, session_id=None, owner_id=None):
        self.owner_ids.append(owner_id)
        return self.runtime


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    agent_latency.reset()
    mcp_http.clear_owner_cache()
    monkeypatch.delenv('WIREUP_MCP_OWNER_CACHE_SECONDS', raising=False)
    yield
    agent_latency.reset()
    mcp_http.clear_owner_cache()


def test_snapshot_separates_tool_cost_from_turn_latency():
    for ms in (10, 20, 30, 40, 100):
        agent_latency.record_tool('add_component', ms, True)
    agent_latency.record_tool('compile_firmware', 5, False)
    agent_latency.record_turn(
        thread_id='t1', duration_ms=1000, ttfb_ms=800, tool_calls=12,
        text_chars=50, error=None, cold_start=False,
    )
    agent_latency.record_turn(
        thread_id='t2', duration_ms=45000, ttfb_ms=40000, tool_calls=0,
        text_chars=0, error='free usage limit', cold_start=True,
    )

    snap = agent_latency.snapshot()
    assert snap['tools']['count'] == 6
    assert snap['tools']['p50_ms'] == 20  # 5,10,20,30,40,100 -> 20
    assert snap['tools']['p95_ms'] == 100
    assert snap['tools']['errors'] == 1
    # nearest-rank percentile over two samples: p50 picks the first (0 tools),
    # p95 picks the second (12 tools).
    assert snap['turns']['tool_calls_per_turn']['p50'] == 0
    assert snap['turns']['tool_calls_per_turn']['p95'] == 12
    assert snap['turns']['errors'] == 1
    assert snap['turns']['cold_starts'] == 1
    assert snap['turns']['ttfb']['count'] == 2
    assert snap['recent_turns'][0]['thread'] == 't2'

    agent_latency.reset()
    assert agent_latency.snapshot()['tools']['count'] == 0
    assert agent_latency.snapshot()['turns']['count'] == 0


def test_latency_endpoint_is_readable_with_the_status_access_rules():
    agent_latency.record_tool('status', 12.5, True)
    with TestClient(create_app(api_key='test')) as client:
        response = client.get('/api/agent/latency')
    assert response.status_code == 200
    body = response.json()
    assert body['tools']['count'] == 1
    assert body['tools']['slowest'][0]['name'] == 'status'
    assert 'hint' in body


def _dispatch_twice(monkeypatch, resolved_owner):
    calls = []

    async def resolve(session_id):
        calls.append(session_id)
        return resolved_owner

    monkeypatch.setattr(agent_threads, 'owner_id_for_agent_session', resolve)
    registry = _FakeRegistry()
    monkeypatch.setattr(mcp_http, 'registry', registry)
    asyncio.run(mcp_http.dispatch('status', {}, 'ses_1'))
    asyncio.run(mcp_http.dispatch('status', {}, 'ses_1'))
    return calls, registry


def test_a_resolved_tenant_is_reused_across_tool_calls(monkeypatch):
    monkeypatch.setenv('WIREUP_MCP_OWNER_CACHE_SECONDS', '30')
    calls, registry = _dispatch_twice(monkeypatch, 'user:123')
    assert calls == ['ses_1']  # one DB resolution instead of two
    assert registry.owner_ids == ['user:123', 'user:123']
    assert agent_latency.snapshot()['tools']['count'] == 2


def test_unbound_sessions_are_never_cached(monkeypatch):
    monkeypatch.setenv('WIREUP_MCP_OWNER_CACHE_SECONDS', '30')
    calls, registry = _dispatch_twice(monkeypatch, None)
    assert calls == ['ses_1', 'ses_1']
    assert registry.owner_ids == [None, None]


def test_owner_cache_can_be_disabled(monkeypatch):
    monkeypatch.setenv('WIREUP_MCP_OWNER_CACHE_SECONDS', '0')
    calls, _ = _dispatch_twice(monkeypatch, 'user:123')
    assert calls == ['ses_1', 'ses_1']


def test_owner_cache_invalidation_is_immediate(monkeypatch):
    monkeypatch.setenv('WIREUP_MCP_OWNER_CACHE_SECONDS', '30')
    calls = []

    async def resolve(session_id):
        calls.append(session_id)
        return 'user:123'

    monkeypatch.setattr(agent_threads, 'owner_id_for_agent_session', resolve)
    monkeypatch.setattr(mcp_http, 'registry', _FakeRegistry())
    asyncio.run(mcp_http.dispatch('status', {}, 'ses_1'))
    mcp_http.invalidate_owner_cache('ses_1')
    asyncio.run(mcp_http.dispatch('status', {}, 'ses_1'))
    assert calls == ['ses_1', 'ses_1']

    asyncio.run(mcp_http.dispatch('status', {}, 'ses_1'))
    assert calls == ['ses_1', 'ses_1']
    mcp_http.clear_owner_cache()
    asyncio.run(mcp_http.dispatch('status', {}, 'ses_1'))
    assert len(calls) == 3
