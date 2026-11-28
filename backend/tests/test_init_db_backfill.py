"""Boot must upgrade old tables: `create_all` never alters them."""

import asyncio

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

import backend.wireup.core.database as database


def test_ensure_model_columns_backfills_legacy_agent_tables(tmp_path):
    async def run():
        engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "legacy.db"}')
        async with engine.begin() as conn:
            await conn.execute(text(
                'CREATE TABLE agent_threads (id VARCHAR(36) PRIMARY KEY, owner VARCHAR(64), '
                'title VARCHAR(200), box_session_id VARCHAR(120), created_at DATETIME, updated_at DATETIME)'))
            await conn.execute(text(
                'CREATE TABLE agent_messages (id VARCHAR(36) PRIMARY KEY, thread_id VARCHAR(36), '
                'role VARCHAR(20), text TEXT, model VARCHAR(120), tools JSON, error TEXT, '
                'created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)'))
            await conn.run_sync(database._ensure_model_columns)
            await conn.run_sync(database._ensure_model_columns)  # idempotent
            messages = await conn.run_sync(
                lambda c: {column['name'] for column in inspect(c).get_columns('agent_messages')})
            threads = await conn.run_sync(
                lambda c: {column['name'] for column in inspect(c).get_columns('agent_threads')})
        return messages, threads

    messages, threads = asyncio.run(run())
    assert {'project_id', 'project_name', 'provider', 'input_tokens', 'output_tokens',
            'reasoning_tokens', 'cache_read_tokens', 'cache_write_tokens', 'cost_usd'} <= messages
    assert {'project_id', 'project_name'} <= threads
