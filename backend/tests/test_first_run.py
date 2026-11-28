"""A fresh install must be enterable and must actually render.

Three defects found by opening the app end to end:

1. A brand-new database had zero users and `/login` was the only route in, so
   every install was a dead end. `ensure_bootstrap_admin` seeds exactly one
   administrator, and only on an empty users table.
2. The packaged desktop window opened `http://127.0.0.1:<port>/index.html`,
   which the backend answered with JSON 404: the studio never rendered.
3. `sh -lc` re-read `/etc/profile`, so every Software Box command printed
   `sh: 1: source: not found` into the user's Server logs.
"""

import asyncio

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

import backend.wireup.core.bootstrap as bootstrap
from backend.wireup.core.auth import PRIMARY_ADMIN_EMAIL, verify_password
from backend.wireup.core.db_models import User


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def empty_db(tmp_path, monkeypatch):
    """Point the process at a throwaway SQLite database with an empty schema."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    path = tmp_path / 'fresh.db'
    engine = create_async_engine(f'sqlite+aiosqlite:///{path}')
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def build():
        from backend.wireup.core.db_models import Base

        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    _run(build())
    monkeypatch.setattr(bootstrap, 'AsyncSessionLocal', sessions)
    monkeypatch.setattr(bootstrap, 'DATABASE_URL', f'sqlite+aiosqlite:///{path}')
    monkeypatch.setenv('WIREUP_ADMIN_PASSWORD_FILE', str(tmp_path / 'admin.txt'))
    monkeypatch.setenv('WIREUP_ADMIN_PASSWORD', '')
    return tmp_path, sessions


def _admin_count(sessions):
    async def count():
        async with sessions() as db:
            return (await db.execute(select(func.count()).select_from(User))).scalar() or 0

    return _run(count())


def _admin(sessions, password):
    async def check():
        async with sessions() as db:
            user = (await db.execute(select(User).where(User.email == PRIMARY_ADMIN_EMAIL))).scalar_one()
            return user.role, user.is_active, verify_password(password, user.password_hash)

    return _run(check())


def test_empty_database_is_seeded_with_one_admin_whose_password_file_works(empty_db):
    root, sessions = empty_db
    status = _run(bootstrap.ensure_bootstrap_admin())

    assert status['email'] == PRIMARY_ADMIN_EMAIL
    assert status['generated_password'] is True
    assert _admin_count(sessions) == 1

    secret_file = root / 'admin.txt'
    password = secret_file.read_text(encoding='utf-8').split('password: ', 1)[1].split('\n', 1)[0]
    assert _admin(sessions, password) == ('admin', True, True)
    # 0600 on POSIX: only the installing user may read it.
    assert secret_file.stat().st_mode & 0o077 == 0


def test_a_populated_database_is_never_touched(empty_db):
    _root, sessions = empty_db
    _run(bootstrap.ensure_bootstrap_admin())

    status = _run(bootstrap.ensure_bootstrap_admin())

    assert status is None
    assert _admin_count(sessions) == 1


def test_operator_supplied_password_is_used_and_never_written_to_disk(empty_db, monkeypatch):
    root, sessions = empty_db
    monkeypatch.setenv('WIREUP_ADMIN_PASSWORD', 'operator-chosen-password')

    status = _run(bootstrap.ensure_bootstrap_admin())

    assert status['generated_password'] is False
    assert not (root / 'admin.txt').exists()
    assert _admin(sessions, 'operator-chosen-password') == ('admin', True, True)


def test_weak_operator_password_falls_back_to_a_generated_one(empty_db, monkeypatch):
    root, sessions = empty_db
    monkeypatch.setenv('WIREUP_ADMIN_PASSWORD', 'short')

    status = _run(bootstrap.ensure_bootstrap_admin())

    assert status['generated_password'] is True
    assert (root / 'admin.txt').is_file()


def test_password_file_sits_next_to_the_database(monkeypatch, tmp_path):
    monkeypatch.delenv('WIREUP_ADMIN_PASSWORD_FILE', raising=False)
    monkeypatch.setattr(bootstrap, 'DATABASE_URL', f'sqlite+aiosqlite:///{tmp_path}/data/wireup-local.db')

    assert bootstrap.password_file_path() == tmp_path / 'data' / bootstrap.PASSWORD_FILE_NAME


def test_studio_build_is_served_at_the_origin_root(tmp_path):
    """`/index.html` and client routes return the app, `/api/*` still 404s as JSON."""
    from backend.wireup.core.spa import mount_studio
    from fastapi import FastAPI

    dist = tmp_path / 'dist'
    (dist / 'assets').mkdir(parents=True)
    (dist / 'index.html').write_text('<!doctype html><div id="root"></div>', encoding='utf-8')
    (dist / 'assets' / 'app-abc123.js').write_text('console.log(1)', encoding='utf-8')
    (dist / 'favicon.svg').write_text('<svg/>', encoding='utf-8')

    app = FastAPI()

    @app.get('/api/health')
    async def health():
        return {'status': 'ok'}

    assert mount_studio(app, dist=dist) == dist
    client = TestClient(app)

    for path in ('/', '/index.html', '/login', '/project/abc123/studio'):
        response = client.get(path)
        assert response.status_code == 200, path
        assert '<div id="root">' in response.text
        assert response.headers['cache-control'] == 'no-cache'

    asset = client.get('/assets/app-abc123.js')
    assert asset.status_code == 200 and 'immutable' in asset.headers['cache-control']

    assert client.get('/favicon.svg').text == '<svg/>'
    assert client.get('/api/health').json() == {'status': 'ok'}
    missing = client.get('/api/does-not-exist')
    assert missing.status_code == 404 and missing.json() == {'detail': 'Not Found'}


def test_no_build_means_no_mount(tmp_path):
    from fastapi import FastAPI

    from backend.wireup.core.spa import mount_studio

    assert mount_studio(FastAPI(), root=tmp_path) is None


def test_software_box_does_not_read_the_machine_profile(tmp_path, monkeypatch):
    """The reported `sh: 1: source: not found` came from `sh -l` sourcing /etc/profile."""
    from backend.wireup.software.software_box import LocalSoftwareRunner

    profile = tmp_path / 'profile'
    profile.write_text('source /nonexistent/rc\n', encoding='utf-8')
    monkeypatch.setenv('ENV', str(profile))

    runner = LocalSoftwareRunner(root_dir=tmp_path / 'workspaces')
    result = _run(runner.exec_command('logcheck', 'echo ready', timeout_s=10))

    assert result['exit_code'] == 0
    assert result['stdout'].strip() == 'ready'
    assert result['stderr'].strip() == ''
