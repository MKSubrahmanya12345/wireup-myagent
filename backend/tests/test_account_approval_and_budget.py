"""Account approval with a fixed password, and per-account lifetime $ caps.

Covers the two operator promises:

* an approved email signs in with the fixed approval password, and nothing
  else signs in before approval;
* the cap is a lifetime TOTAL: spend 5 of 10, the panel says 5 spent / 5 left,
  retyping 10 keeps the ceiling at 10 (never 15), and the next metered turn is
  refused once spend reaches it.
"""

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.wireup.accounts.budget as budget
from backend.wireup.core.auth import create_access_token, get_password_hash, verify_password
from backend.wireup.accounts.auth_routes import router as auth_router
from backend.wireup.admin.admin_routes import router as admin_router
from backend.wireup.core.database import get_db
from backend.wireup.core.db_models import AgentMessage, AgentThread, User
from backend.wireup.accounts.account_access import DEFAULT_APPROVAL_PASSWORD

# One source of truth: the test must describe the default the code ships, not a
# copy that silently drifts. The fixture also clears the env override, so this
# really is the shipped value.
APPROVAL_PASSWORD = DEFAULT_APPROVAL_PASSWORD


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv('JWT_SECRET_KEY', 'j' * 40)
    monkeypatch.delenv('WIREUP_APPROVAL_PASSWORD', raising=False)
    monkeypatch.delenv('WIREUP_DEFAULT_BUDGET_USD', raising=False)

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'approval.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def build():
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: User.__table__.create(sync))
            await conn.run_sync(lambda sync: AgentThread.__table__.create(sync))
            await conn.run_sync(lambda sync: AgentMessage.__table__.create(sync))
            await conn.execute(text(
                'CREATE TABLE projects (id CHAR(36) PRIMARY KEY, user_id CHAR(36), name VARCHAR(255), '
                'board VARCHAR(120), updated_at TIMESTAMP)'))

    asyncio.run(build())

    async def override_db():
        async with sessions() as session:
            yield session

    app = FastAPI()
    app.include_router(admin_router)
    app.include_router(auth_router)
    app.dependency_overrides[get_db] = override_db

    admin_id = uuid.uuid4()

    async def seed():
        async with sessions() as db:
            db.add(User(
                id=admin_id, email='admin@wireup.space',
                password_hash=get_password_hash('password123'),
                full_name='Admin', role='admin', is_active=True,
                approval_status='approved',
            ))
            await db.commit()

    asyncio.run(seed())
    token = create_access_token(data={'sub': str(admin_id), 'email': 'admin@wireup.space', 'role': 'admin'})

    with TestClient(app) as client:
        yield client, token, sessions


def _record_spend(sessions, user_id, amounts):
    """Write assistant turns into the usage ledger (what a real turn does)."""

    async def write():
        async with sessions() as db:
            thread = AgentThread(
                id=str(uuid.uuid4()), owner=f'user:{user_id}', title='Budgeted chat',
                created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
            )
            db.add(thread)
            await db.flush()
            for index, amount in enumerate(amounts):
                db.add(AgentMessage(
                    id=str(uuid.uuid4()), thread_id=thread.id, role='assistant',
                    text=f'turn {index}', model='openai.gpt-5.6-luna',
                    provider='amazon-bedrock', input_tokens=1000, output_tokens=500,
                    cost_usd=amount, created_at=datetime.now(timezone.utc),
                ))
            await db.commit()

    asyncio.run(write())


def test_request_access_creates_a_pending_account_that_cannot_sign_in(store):
    client, token, _ = store

    asked = client.post('/api/auth/request-access', json={'email': 'newcomer@example.com', 'full_name': 'New Comer'})
    assert asked.status_code == 202, asked.text
    assert asked.json()['status'] == 'pending'

    # The pending account exists and is visible to the administrator.
    pending = client.get('/api/admin/users?status=pending', headers={'Authorization': f'Bearer {token}'})
    assert pending.status_code == 200
    assert [row['email'] for row in pending.json()] == ['newcomer@example.com']
    row = pending.json()[0]
    assert row['approval_status'] == 'pending'
    assert row['is_active'] is False

    # Signing in is refused: the password the request stored is unguessable.
    denied = client.post('/api/auth/login', json={'email': 'newcomer@example.com', 'password': APPROVAL_PASSWORD})
    assert denied.status_code == 401


def test_approve_hands_over_the_fixed_password_and_login_works(store):
    client, token, sessions = store
    client.post('/api/auth/request-access', json={'email': 'invitee@example.com'})

    listed = client.get('/api/admin/users?status=pending', headers={'Authorization': f'Bearer {token}'})
    user_id = listed.json()[0]['id']

    approved = client.post(f'/api/admin/users/{user_id}/approve', headers={'Authorization': f'Bearer {token}'})
    assert approved.status_code == 200, approved.text
    assert approved.json()['approval_status'] == 'approved'
    assert approved.json()['issued_password'] == APPROVAL_PASSWORD

    signed_in = client.post('/api/auth/login', json={'email': 'invitee@example.com', 'password': APPROVAL_PASSWORD})
    assert signed_in.status_code == 200, signed_in.text
    assert signed_in.json()['user']['email'] == 'invitee@example.com'

    # The fixed password is what is actually stored (hashed, never plaintext).
    async def stored_hash():
        async with sessions() as db:
            row = await db.get(User, uuid.UUID(user_id))
            return row.password_hash

    assert verify_password(APPROVAL_PASSWORD, asyncio.run(stored_hash()))


def test_rejecting_an_account_blocks_login(store):
    client, token, _ = store
    client.post('/api/auth/request-access', json={'email': 'declined@example.com'})
    user_id = client.get('/api/admin/users?status=pending', headers={'Authorization': f'Bearer {token}'}).json()[0]['id']
    client.post(f'/api/admin/users/{user_id}/approve', headers={'Authorization': f'Bearer {token}'})

    rejected = client.post(f'/api/admin/users/{user_id}/reject', headers={'Authorization': f'Bearer {token}'})
    assert rejected.status_code == 200
    assert rejected.json()['approval_status'] == 'rejected'

    # Rejection replaces the stored credential, so the shared password no
    # longer matches at all. That answers 401 rather than leaking that the
    # address has an account — the important part is that it cannot sign in.
    denied = client.post('/api/auth/login', json={'email': 'declined@example.com', 'password': APPROVAL_PASSWORD})
    assert denied.status_code == 401


def test_a_rejected_account_cannot_be_revived_with_the_old_password(store):
    """Rejection rotates the credential; approval is the only way back in."""

    client, token, sessions = store
    created = client.post(
        '/api/admin/users',
        headers={'Authorization': f'Bearer {token}'},
        json={'email': 'revoked@example.com'},
    ).json()['id']
    client.post(f'/api/admin/users/{created}/reject', headers={'Authorization': f'Bearer {token}'})

    assert client.post('/api/auth/login', json={
        'email': 'revoked@example.com', 'password': APPROVAL_PASSWORD}).status_code == 401

    client.post(f'/api/admin/users/{created}/approve', headers={'Authorization': f'Bearer {token}'})
    assert client.post('/api/auth/login', json={
        'email': 'revoked@example.com', 'password': APPROVAL_PASSWORD}).status_code == 200


def test_login_sets_httponly_cookie_and_me_uses_it(store):
    client, token, _ = store
    created = client.post(
        '/api/admin/users',
        headers={'Authorization': f'Bearer {token}'},
        json={'email': 'cookie-user@example.com'},
    )
    assert created.status_code == 201, created.text
    signed_in = client.post('/api/auth/login', json={
        'email': 'cookie-user@example.com', 'password': APPROVAL_PASSWORD})
    assert signed_in.status_code == 200, signed_in.text
    assert 'access_token' not in signed_in.json()
    cookie = signed_in.cookies.get('wireup_session')
    assert cookie
    assert 'httponly' in signed_in.headers.get('set-cookie', '').lower()
    me = client.get('/api/auth/me')
    assert me.status_code == 200, me.text
    assert me.json()['email'] == 'cookie-user@example.com'
    assert client.post('/api/auth/logout').status_code == 200
    assert client.get('/api/auth/me').status_code == 401


def test_approved_user_can_replace_the_shared_password(store):
    client, token, _ = store
    created = client.post(
        '/api/admin/users',
        headers={'Authorization': f'Bearer {token}'},
        json={'email': 'selfserve@example.com'},
    )
    assert created.status_code == 201, created.text
    assert created.json()['issued_password'] == APPROVAL_PASSWORD

    signed_in = client.post('/api/auth/login', json={'email': 'selfserve@example.com', 'password': APPROVAL_PASSWORD})
    assert 'access_token' not in signed_in.json()  # the session is an HttpOnly cookie

    changed = client.post(
        '/api/auth/change-password',
        json={'current_password': APPROVAL_PASSWORD, 'new_password': 'a-private-password'},
    )
    assert changed.status_code == 200, changed.text

    assert client.post('/api/auth/login', json={
        'email': 'selfserve@example.com', 'password': 'a-private-password'}).status_code == 200
    # The shared password no longer opens the account.
    assert client.post('/api/auth/login', json={
        'email': 'selfserve@example.com', 'password': APPROVAL_PASSWORD}).status_code == 401


def test_cap_is_a_lifetime_total_not_a_top_up(store):
    """Spend 5 of 10 → 5 left. Retyping 10 keeps the ceiling at 10, not 15."""

    client, token, sessions = store
    created = client.post(
        '/api/admin/users',
        headers={'Authorization': f'Bearer {token}'},
        json={'email': 'budgeted@example.com', 'budget_usd': 10},
    )
    user_id = created.json()['id']
    _record_spend(sessions, user_id, [3.0, 2.0])

    listed = client.get('/api/admin/users', headers={'Authorization': f'Bearer {token}'})
    row = next(item for item in listed.json() if item['id'] == user_id)
    assert row['budget_usd'] == 10
    assert row['spent_usd'] == 5
    assert row['remaining_usd'] == 5
    assert row['exhausted'] is False

    # Retyping the same total must not add to it.
    reset = client.patch(
        f'/api/admin/users/{user_id}/budget',
        headers={'Authorization': f'Bearer {token}'},
        json={'budget_usd': 10},
    )
    assert reset.status_code == 200, reset.text
    assert reset.json()['budget_usd'] == 10
    assert reset.json()['spent_usd'] == 5
    assert reset.json()['remaining_usd'] == 5

    # Raising it to 15 gives 10 more of headroom, and lowering it to 5 stops it.
    raised = client.patch(
        f'/api/admin/users/{user_id}/budget',
        headers={'Authorization': f'Bearer {token}'},
        json={'budget_usd': 15},
    )
    assert raised.json()['remaining_usd'] == 10

    lowered = client.patch(
        f'/api/admin/users/{user_id}/budget',
        headers={'Authorization': f'Bearer {token}'},
        json={'budget_usd': 4},
    )
    assert lowered.json()['exhausted'] is True
    assert lowered.json()['remaining_usd'] == 0


def test_cap_defaults_to_the_deployment_default_and_can_be_unlimited(store, monkeypatch):
    client, token, _ = store
    monkeypatch.setenv('WIREUP_DEFAULT_BUDGET_USD', '25')

    created = client.post(
        '/api/admin/users',
        headers={'Authorization': f'Bearer {token}'},
        json={'email': 'defaulted@example.com'},
    )
    user_id = created.json()['id']

    listed = client.get('/api/admin/users', headers={'Authorization': f'Bearer {token}'})
    row = next(item for item in listed.json() if item['id'] == user_id)
    assert row['budget_usd'] == 25

    unlimited = client.patch(
        f'/api/admin/users/{user_id}/budget',
        headers={'Authorization': f'Bearer {token}'},
        json={'budget_usd': -1},
    )
    assert unlimited.status_code == 200
    assert unlimited.json()['unlimited'] is True
    assert unlimited.json()['budget_usd'] is None
    assert unlimited.json()['remaining_usd'] is None
    assert unlimited.json()['exhausted'] is False


def test_exhausted_cap_refuses_the_next_metered_turn(store):
    client, token, sessions = store
    created = client.post(
        '/api/admin/users',
        headers={'Authorization': f'Bearer {token}'},
        json={'email': 'exhausted@example.com', 'budget_usd': 10},
    )
    user_id = created.json()['id']
    owner = f'user:{user_id}'

    async def attempt():
        async with sessions() as db:
            return await budget.enforce_for_owner(db, owner)

    # Under the cap: allowed.
    _record_spend(sessions, user_id, [4.0])
    assert asyncio.run(attempt())['remaining_usd'] == 6

    # Over the cap: refused with a message the user can act on.
    _record_spend(sessions, user_id, [6.0])
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as blocked:
        asyncio.run(attempt())
    assert blocked.value.status_code == 402
    assert '10.00' in blocked.value.detail

    # Raising the cap unblocks the account immediately, with no restart.
    client.patch(
        f'/api/admin/users/{user_id}/budget',
        headers={'Authorization': f'Bearer {token}'},
        json={'budget_usd': 20},
    )
    assert asyncio.run(attempt())['remaining_usd'] == 10


def test_unknown_owner_is_not_blocked_by_the_cap(store):
    """Loopback and service callers are not attributable, so they are allowed."""

    _, _, sessions = store

    async def attempt():
        async with sessions() as db:
            return await budget.enforce_for_owner(db, 'token:abc123')

    assert asyncio.run(attempt()) is None


def test_budget_rollup_reports_every_account(store):
    client, token, sessions = store
    first = client.post(
        '/api/admin/users',
        headers={'Authorization': f'Bearer {token}'},
        json={'email': 'rollup-a@example.com', 'budget_usd': 10},
    ).json()['id']
    second = client.post(
        '/api/admin/users',
        headers={'Authorization': f'Bearer {token}'},
        json={'email': 'rollup-b@example.com', 'budget_usd': 10},
    ).json()['id']
    _record_spend(sessions, first, [7.5])
    _record_spend(sessions, second, [1.25])

    rollup = client.get('/api/admin/budgets', headers={'Authorization': f'Bearer {token}'})
    assert rollup.status_code == 200
    body = rollup.json()
    accounts = {row['email']: row for row in body['accounts']}
    assert accounts['rollup-a@example.com']['spent_usd'] == 7.5
    assert accounts['rollup-a@example.com']['remaining_usd'] == 2.5
    assert body['totals']['spent_usd'] == 8.75
    assert body['default_budget_usd'] == 10



class _StubPrompt:
    """Just the fields `_bedrock_thread_prompt` reads before it bills."""

    text = 'blink an LED'
    provider = 'bedrock'
    model = None
    project_id = None
    project_name = None

def test_the_standalone_bedrock_path_is_capped_too(store, monkeypatch):
    """The direct Bedrock turn is the one that bills AWS from this service.

    `thread_prompt` checks the cap before dispatching, but the standalone path
    re-checks it itself, so a future caller that reaches Bedrock another way
    still cannot bill past the ceiling.
    """

    from fastapi import HTTPException

    import backend.wireup.agent.agent_box as agent_box
    import backend.wireup.core.database as database

    client, token, sessions = store
    user_id = client.post(
        '/api/admin/users',
        headers={'Authorization': f'Bearer {token}'},
        json={'email': 'bedrock-cap@example.com', 'budget_usd': 10},
    ).json()['id']
    _record_spend(sessions, user_id, [10.0])

    # The engine the cap is read through is the same one the fixtures use.
    monkeypatch.setattr(database, 'AsyncSessionLocal', sessions)
    monkeypatch.setattr(agent_box.bedrock_provider, 'resolve_model', lambda model: 'a.model')

    async def attempt():
        try:
            await agent_box._bedrock_thread_prompt(
                'thread-1', _StubPrompt(), {'owner': f'user:{user_id}'})
        except HTTPException as error:
            return error
        return None

    blocked = asyncio.run(attempt())
    assert blocked is not None, 'an exhausted cap must refuse the turn before AWS is billed'
    assert blocked.status_code == 402
    assert '10.00' in blocked.detail
