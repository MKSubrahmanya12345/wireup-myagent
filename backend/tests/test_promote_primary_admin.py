"""The Render bootstrap command promotes the existing primary account safely."""

import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.wireup.core.db_models import User
from backend.scripts import promote_primary_admin


def test_promote_primary_admin_updates_existing_account_without_changing_password(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'promote.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def setup_and_read():
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: User.__table__.create(sync))
        async with sessions() as db:
            user = User(
                email="admin@wireup.space",
                password_hash="existing-password-hash",
                full_name="WireUp Admin",
                role="user",
                is_active=False,
            )
            legacy_admin = User(
                email="legacy-admin@example.com",
                password_hash="legacy-password-hash",
                full_name="Former Admin",
                role="admin",
                is_active=True,
            )
            db.add_all([user, legacy_admin])
            await db.commit()

    monkeypatch.setattr(promote_primary_admin, "AsyncSessionLocal", sessions)
    asyncio.run(setup_and_read())

    assert asyncio.run(promote_primary_admin.promote_primary_admin()) == 0

    async def fetch_account():
        async with sessions() as db:
            result = await db.execute(select(User).where(User.email == "admin@wireup.space"))
            account = result.scalar_one()
            legacy = await db.execute(select(User).where(User.email == "legacy-admin@example.com"))
            return account, legacy.scalar_one()

    account, legacy = asyncio.run(fetch_account())
    assert account.role == "admin"
    assert account.is_active is True
    assert account.password_hash == "existing-password-hash"
    assert legacy.role == "user"
    assert asyncio.run(promote_primary_admin.promote_primary_admin()) == 0
    asyncio.run(engine.dispose())
