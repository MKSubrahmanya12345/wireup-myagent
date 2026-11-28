"""Admin usage aggregation: per-prompt ledger -> project/chat/user/model rollups."""

import asyncio
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.wireup.accounts.usage_stats as usage_stats
from backend.wireup.core.db_models import AgentMessage, AgentThread, User


@pytest.fixture()
def usage_store(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "usage.db"}')

    async def build():
        async with engine.begin() as conn:
            for table in (User.__table__, AgentThread.__table__, AgentMessage.__table__):
                await conn.run_sync(lambda sync, t=table: t.create(sync))
            # projects.data is Postgres JSONB; usage_stats needs only id+name.
            await conn.execute(text('CREATE TABLE projects (id VARCHAR(32) PRIMARY KEY, name VARCHAR(255))'))

    asyncio.run(build())
    return async_sessionmaker(engine, expire_on_commit=False)


def test_usage_summary_rolls_up_the_ledger(usage_store):
    user_id = uuid.uuid4()

    async def seed():
        async with usage_store() as db:
            db.add(User(id=user_id, email='a@example.com', full_name='Ada Lovelace', password_hash='x', role='admin'))
            await db.execute(text("INSERT INTO projects (id, name) VALUES ('p1', 'Blinker')"))
            db.add(AgentThread(id='t1', owner=f'user:{user_id}', title='Build a blinker',
                               project_id='p1', project_name='Blinker'))
            db.add(AgentThread(id='t2', owner=f'user:{user_id}', title='Fix the sensor'))
            db.add(AgentMessage(id='m1', thread_id='t1', role='assistant', text='ok',
                                model='moonshotai.kimi-k2.5', provider='amazon-bedrock',
                                project_id='p1', project_name='Blinker',
                                input_tokens=1000, output_tokens=100, cost_usd=0.0012))
            db.add(AgentMessage(id='m2', thread_id='t1', role='assistant', text='ok',
                                model='big-pickle', provider='opencode',
                                project_id='p1', project_name='Blinker',
                                input_tokens=500, output_tokens=50, cost_usd=0.0))
            db.add(AgentMessage(id='m3', thread_id='t2', role='assistant', text='ok',
                                model='global.anthropic.claude-sonnet-5', provider='amazon-bedrock',
                                input_tokens=200, output_tokens=20, cost_usd=0.0006))
            db.add(AgentMessage(id='m4', thread_id='t2', role='user', text='hi'))  # never billed
            await db.commit()

    async def run():
        await seed()
        async with usage_store() as db:
            return await usage_stats.usage_summary(db, days=30, recent=10)

    summary = asyncio.run(run())
    assert summary['totals']['prompts'] == 3
    assert summary['totals']['input_tokens'] == 1700
    assert summary['totals']['cost_usd'] == pytest.approx(0.0018)
    assert summary['today']['prompts'] == 3

    (project,) = [row for row in summary['per_project'] if row['project_id'] == 'p1']
    assert project['prompts'] == 2 and project['project_name'] == 'Blinker'

    (chat,) = [row for row in summary['per_chat'] if row['thread_id'] == 't1']
    assert chat['prompts'] == 2 and chat['title'] == 'Build a blinker' and chat['user_name'] == 'Ada Lovelace'

    (user,) = summary['per_user']
    assert user['user_name'] == 'Ada Lovelace' and user['prompts'] == 3

    providers = {row['provider']: row['prompts'] for row in summary['per_provider']}
    assert providers == {'amazon-bedrock': 2, 'opencode': 1}
    assert summary['recent_prompts'][0]['id'] == 'm3'  # newest first
    assert summary['active_users'] == 1 and summary['active_chats'] == 2
