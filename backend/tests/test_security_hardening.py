"""Regression tests for tenant, guest-token and project-file boundaries."""

import asyncio
from pathlib import Path

import pytest
from fastapi import HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials

from backend.wireup.core import auth
from backend.wireup.hardware.hardware import HardwareService


class BrokenSession:
    """Simulates a database outage at the exact point a route needs the DB."""

    async def __aenter__(self):
        raise RuntimeError('database unavailable')

    async def __aexit__(self, *args):
        return False


def request_from(host: str) -> Request:
    return Request({'type': 'http', 'client': (host, 1234), 'headers': []})


def guest_credentials() -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme='Bearer', credentials='guest-token')


@pytest.mark.parametrize(
    ('allow', 'deployment', 'host', 'expected'),
    [
        ('1', '', '127.0.0.1', True),
        ('1', '', '::1', True),
        ('1', '', '203.0.113.5', False),
        ('0', '', '127.0.0.1', False),
        ('1', 'production', '127.0.0.1', False),
    ],
)
def test_guest_token_is_opt_in_loopback_only(monkeypatch, allow, deployment, host, expected):
    monkeypatch.delenv('WIREUP_DEPLOYMENT', raising=False)
    monkeypatch.setenv('WIREUP_ALLOW_GUEST_TOKEN', allow)
    if deployment:
        monkeypatch.setenv('WIREUP_DEPLOYMENT', deployment)
    assert auth._local_guest_allowed(request_from(host)) is expected


def test_guest_token_is_not_accepted_without_the_opt_in(monkeypatch):
    monkeypatch.delenv('WIREUP_DEPLOYMENT', raising=False)
    monkeypatch.delenv('WIREUP_ALLOW_GUEST_TOKEN', raising=False)
    monkeypatch.setenv('JWT_SECRET_KEY', 'k' * 40)
    with pytest.raises(HTTPException) as error:
        asyncio.run(auth.get_current_user(request_from('127.0.0.1'), guest_credentials(), None))
    assert error.value.status_code == 401


def test_create_does_not_leave_a_json_only_project_when_db_write_fails(tmp_path: Path, monkeypatch):
    service = HardwareService(tmp_path / 'data', projects_root=tmp_path / 'projects')

    async def failed_save(project, user_id):
        return False

    monkeypatch.setattr(service, '_save_to_db', failed_save)
    with pytest.raises(HTTPException) as error:
        asyncio.run(service.create_project_multitenant('Owned', 'arduino-uno', 'user-1'))
    assert error.value.status_code == 503
    assert list((tmp_path / 'data').glob('*.json')) == []
    assert list((tmp_path / 'projects').glob('*')) == []


def test_list_fallback_never_leaks_another_tenant(tmp_path: Path, monkeypatch):
    service = HardwareService(tmp_path / 'data', projects_root=tmp_path / 'projects')
    mine = service.create_project('Mine', 'arduino-uno')
    theirs = service.create_project('Theirs', 'arduino-uno')
    for project_id, owner in ((mine['id'], 'user-1'), (theirs['id'], 'user-2')):
        full = service._load(project_id)
        full['_user_id'] = owner
        service._save(full)
    monkeypatch.setattr(service, 'list_projects', lambda: {
        'projects': [{'id': item['id'], 'name': item['name']} for item in (mine, theirs)]
    })
    monkeypatch.setattr('backend.wireup.core.database.AsyncSessionLocal', BrokenSession)

    listed = asyncio.run(service.list_projects_multitenant('user-1'))
    assert [item['id'] for item in listed['projects']] == [mine['id']]


def test_delete_keeps_local_files_when_the_db_delete_fails(tmp_path: Path, monkeypatch):
    service = HardwareService(tmp_path / 'data', projects_root=tmp_path / 'projects')
    created = service.create_project('Owned', 'arduino-uno')
    full = service._load(created['id'])
    full['_user_id'] = 'user-1'
    service._save(full)

    async def load_from_db(project_id, user_id=None):
        return service._load(project_id)

    monkeypatch.setattr(service, '_load_from_db', load_from_db)
    monkeypatch.setattr('backend.wireup.core.database.AsyncSessionLocal', BrokenSession)

    with pytest.raises(HTTPException) as error:
        asyncio.run(service.delete_project_multitenant(created['id'], 'user-1'))
    assert error.value.status_code == 503
    assert service._path(created['id']).is_file()
    assert (tmp_path / 'projects' / created['id']).is_dir()
