"""A deployment ingress credential is not a substitute for user identity.

The browser sends its signed-in user's JWT. If a legacy client also supplies
an ingress bearer, the backend still resolves and authorizes the user JWT.
"""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.wireup.admin.admin_routes import router as admin_router
from backend.wireup.admin.beta_telemetry import router as beta_telemetry_router
from backend.app import create_app
from backend.wireup.core.auth import create_access_token, get_password_hash, is_primary_admin
from backend.wireup.accounts.hardware_auth import check_project_access
from backend.wireup.core.database import get_db
from backend.wireup.core.db_models import AgentMessage, AgentThread, BetaEvent, BetaFeedback, User

INGRESS = 'i' * 40


@pytest.fixture()
def admin_client(tmp_path, monkeypatch):
    monkeypatch.setenv('JWT_SECRET_KEY', 'j' * 40)
    monkeypatch.setenv('WIREUP_ACCESS_TOKEN', INGRESS)

    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "auth.db"}')

    async def build():
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: User.__table__.create(sync))
            await conn.run_sync(lambda sync: BetaEvent.__table__.create(sync))
            await conn.run_sync(lambda sync: BetaFeedback.__table__.create(sync))
            # The account list reports live metered spend from the usage ledger.
            await conn.run_sync(lambda sync: AgentThread.__table__.create(sync))
            await conn.run_sync(lambda sync: AgentMessage.__table__.create(sync))
            # Project.data is JSONB, which SQLite cannot render; the list route
            # only counts rows, so a plain stand-in table is enough.
            await conn.execute(text(
                'CREATE TABLE projects (id CHAR(36) PRIMARY KEY, user_id CHAR(36), name VARCHAR(255), '
                'board VARCHAR(120), updated_at TIMESTAMP)'))

    asyncio.run(build())
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def seed():
        async with sessions() as db:
            user = User(
                email='admin@wireup.space',
                password_hash=get_password_hash('password123'),
                full_name='Admin',
                role='admin',
                is_active=True,
            )
            rogue_admin = User(
                email='other-admin@example.com',
                password_hash=get_password_hash('password123'),
                full_name='Other Admin',
                role='admin',
                is_active=True,
            )
            db.add_all([user, rogue_admin])
            await db.commit()
            await db.refresh(user)
            await db.refresh(rogue_admin)
            return user, rogue_admin

    user, rogue_admin = asyncio.run(seed())
    token = create_access_token(data={'sub': str(user.id), 'email': user.email, 'role': 'admin'})
    rogue_token = create_access_token(data={'sub': str(rogue_admin.id), 'email': rogue_admin.email, 'role': 'admin'})

    async def override_db():
        async with sessions() as session:
            yield session

    app = FastAPI()
    app.include_router(admin_router)
    app.include_router(beta_telemetry_router)
    app.dependency_overrides[get_db] = override_db
    with TestClient(app) as client:
        yield client, token, rogue_token


def test_ingress_bearer_plus_user_token_authenticates(admin_client):
    """Sending the shared token must not hide the user's identity."""

    client, token, _ = admin_client
    response = client.get(
        '/api/admin/users',
        headers={'Authorization': f'Bearer {INGRESS}', 'X-User-Token': token},
    )
    assert response.status_code == 200, response.text
    assert {item['email'] for item in response.json()} == {'admin@wireup.space', 'other-admin@example.com'}


def test_user_token_alone_still_authenticates(admin_client):
    client, token, _ = admin_client
    response = client.get('/api/admin/users', headers={'Authorization': f'Bearer {token}'})
    assert response.status_code == 200, response.text


def test_ingress_bearer_without_a_user_token_is_rejected(admin_client):
    """The shared token is not a user: it must not grant admin access."""

    client, _, _ = admin_client
    response = client.get('/api/admin/users', headers={'Authorization': f'Bearer {INGRESS}'})
    assert response.status_code == 401
    assert response.headers['www-authenticate'] == 'Bearer'


def test_missing_credentials_report_401_not_403(admin_client):
    client, _, _ = admin_client
    response = client.get('/api/admin/users')
    assert response.status_code == 401


def test_another_admin_role_cannot_access_admin_api(admin_client):
    client, _, rogue_token = admin_client
    response = client.get(
        '/api/admin/users',
        headers={'Authorization': f'Bearer {rogue_token}'},
    )
    assert response.status_code == 403


def test_only_designated_admin_gets_cross_tenant_project_access():
    project = {'id': 'project-1', '_user_id': 'owner-id'}
    rogue_admin = SimpleNamespace(id='rogue-id', role='admin', email='other-admin@example.com')
    primary_admin = SimpleNamespace(id='primary-id', role='admin', email='admin@wireup.space')
    ordinary_user = SimpleNamespace(id='ordinary-id', role='user', email='user@example.com')

    assert not is_primary_admin(rogue_admin)
    assert is_primary_admin(primary_admin)
    with pytest.raises(HTTPException) as denied:
        check_project_access(project, rogue_admin)
    assert denied.value.status_code == 403
    with pytest.raises(HTTPException):
        check_project_access(project, ordinary_user)
    check_project_access(project, primary_admin)


def test_production_private_routes_reject_ingress_without_user_identity(monkeypatch):
    """A valid deployment bearer admits traffic but never identifies a tenant."""
    from fastapi import HTTPException, Request
    from backend.wireup.accounts.hardware_auth import get_current_user_optional

    monkeypatch.setenv('WIREUP_DEPLOYMENT', 'production')
    request = Request({
        'type': 'http', 'method': 'GET', 'path': '/api/hardware/projects',
        'headers': [(b'authorization', f'Bearer {INGRESS}'.encode())],
        'client': ('203.0.113.8', 5000), 'server': ('api.test', 443),
        'scheme': 'https', 'query_string': b'',
        'wireup.security': {'production': True, 'authenticated': True},
    })
    with pytest.raises(HTTPException) as error:
        asyncio.run(get_current_user_optional(request, user=None))
    assert error.value.status_code == 401


def test_beta_telemetry_is_authenticated_validated_and_visible_to_admin(admin_client):
    client, token, _ = admin_client
    headers = {'Authorization': f'Bearer {token}'}
    session_id = '2db31b4f-0de0-4b9e-bd90-4ae48b909830'

    batch = [
        {'event_name': 'session_started', 'event_id': '3db31b4f-0de0-4b9e-bd90-4ae48b909831', 'session_id': session_id, 'route': '/'},
        {'event_name': 'page_view', 'event_id': '4db31b4f-0de0-4b9e-bd90-4ae48b909832', 'session_id': session_id, 'route': '/project/:id'},
        {'event_name': 'feature_used', 'event_id': '5db31b4f-0de0-4b9e-bd90-4ae48b909833', 'session_id': session_id, 'route': '/project/:id', 'feature': 'preflight_bom'},
        {'event_name': 'client_error', 'event_id': '6db31b4f-0de0-4b9e-bd90-4ae48b909834', 'session_id': session_id, 'route': '/agent', 'error_type': 'TypeError', 'error_fingerprint': '0123456789abcdef'},
    ]
    response = client.post('/api/beta/events', headers=headers, json={'events': batch})
    assert response.status_code == 202, response.text
    assert response.json() == {'accepted': 4}
    retry = client.post('/api/beta/events', headers=headers, json={'events': batch})
    assert retry.status_code == 202
    assert retry.json() == {'accepted': 0}

    invalid = client.post('/api/beta/events', headers=headers, json={'events': [
        {'event_name': 'client_error', 'event_id': '7db31b4f-0de0-4b9e-bd90-4ae48b909835', 'session_id': session_id, 'route': '/agent', 'error_type': 'TypeError'},
    ]})
    assert invalid.status_code == 422
    private_route = client.post('/api/beta/events', headers=headers, json={'events': [
        {'event_name': 'page_view', 'event_id': '8db31b4f-0de0-4b9e-bd90-4ae48b909836', 'session_id': session_id, 'route': '/project/private-project-name'},
    ]})
    assert private_route.status_code == 422

    feedback_response = client.post('/api/beta/feedback', headers=headers, json={
        'category': 'bug', 'rating': 2, 'message': 'Preflight button gave an unexpected error.', 'route': '/project/:id',
    })
    assert feedback_response.status_code == 201, feedback_response.text
    feedback_id = feedback_response.json()['id']

    summary = client.get('/api/admin/beta/summary?days=30', headers=headers)
    assert summary.status_code == 200, summary.text
    data = summary.json()
    assert data['active_testers'] == 1
    assert data['page_views'] == 1
    assert data['feature_uses'] == 1
    assert data['client_errors'] == 1
    assert data['new_feedback_count'] == 1
    assert data['top_routes'][0] == {'route': '/project/:id', 'views': 1}
    assert data['feedback'][0]['message'] == 'Preflight button gave an unexpected error.'
    assert data['issues'][0]['properties']['error_fingerprint'] == '0123456789abcdef'

    updated = client.patch(
        f'/api/admin/beta/feedback/{feedback_id}',
        headers=headers,
        json={'status': 'planned'},
    )
    assert updated.status_code == 200
    assert updated.json()['status'] == 'planned'


def test_beta_telemetry_rejects_anonymous_ingestion(admin_client):
    client, _, _ = admin_client
    response = client.post('/api/beta/feedback', json={
        'category': 'idea', 'message': 'This should require a signed-in account.', 'route': '/',
    })
    assert response.status_code == 401


def test_admin_api_does_not_accept_admin_role_grants(admin_client):
    client, token, _ = admin_client
    headers = {'Authorization': f'Bearer {token}'}
    create_response = client.post(
        '/api/admin/users',
        headers=headers,
        json={'email': 'new@example.com', 'password': 'password123', 'role': 'admin'},
    )
    update_response = client.patch(
        '/api/admin/users/00000000-0000-0000-0000-000000000001',
        headers=headers,
        json={'role': 'admin'},
    )
    assert create_response.status_code == 422
    assert update_response.status_code == 422
