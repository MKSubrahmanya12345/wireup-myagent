"""The manual OpenCode TUI must bind an owner before it can start."""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

import backend.wireup.admin.admin_routes as admin_routes
import backend.wireup.agent.agent_box as agent_box
import backend.wireup.agent.agent_threads as agent_threads


class Request:
    method = 'POST'

    async def body(self):
        return b'{"opencode_session_id":"attacker-session"}'


def test_terminal_session_is_server_created_and_owner_bound(monkeypatch):
    events = []
    monkeypatch.setenv('OPENCODE_SERVER_PASSWORD', 'test-secret')
    monkeypatch.setattr(agent_box, '_base_url', lambda: 'https://box.test')

    async def create(owner, title):
        events.append(('create', owner))
        return {'id': 'thread-1'}

    async def open_box(title, *, raise_auth):
        events.append(('open', title))
        return 'ses_server_created'

    async def set_box(thread, session):
        events.append(('persist', session))

    async def load(thread, owner):
        return SimpleNamespace(box_session_id='ses_server_created')

    async def delete(thread, owner):
        raise AssertionError('should not delete successful binding')

    def transport(request):
        body = json.loads(request.content)
        events.append(('pty', body['opencode_session_id']))
        assert request.headers['authorization'] == 'Bearer test-secret'
        return httpx.Response(200, json={'session': 'pty-1'})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(admin_routes.httpx, 'AsyncClient', lambda **kwargs: real_client(
        transport=httpx.MockTransport(transport), **kwargs))
    monkeypatch.setattr(agent_threads, 'create_thread', create)
    monkeypatch.setattr(agent_threads, 'set_box_session', set_box)
    monkeypatch.setattr(agent_threads, 'load_thread', load)
    monkeypatch.setattr(agent_threads, 'delete_thread', delete)
    monkeypatch.setattr(agent_box, '_open_session', open_box)
    result = asyncio.run(admin_routes.agent_box_terminal(Request(), admin=SimpleNamespace(id='admin-uuid')))
    assert result == {'session': 'pty-1'}
    assert events == [('create', 'user:admin-uuid'), ('open', 'Admin terminal'),
                      ('persist', 'ses_server_created'), ('pty', 'ses_server_created')]


def test_terminal_refuses_when_binding_cannot_be_persisted(monkeypatch):
    monkeypatch.setenv('OPENCODE_SERVER_PASSWORD', 'test-secret')
    monkeypatch.setattr(agent_box, '_base_url', lambda: 'https://box.test')

    async def missing(owner, title):
        return None

    monkeypatch.setattr(agent_threads, 'create_thread', missing)
    with pytest.raises(HTTPException) as error:
        asyncio.run(admin_routes.agent_box_terminal(Request(), admin=SimpleNamespace(id='admin-uuid')))
    assert error.value.status_code == 503
