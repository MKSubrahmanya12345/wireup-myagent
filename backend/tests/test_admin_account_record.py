"""Account dossier data is grouped by account and never crosses tenant owners."""

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.wireup.accounts.account_record import account_record, thread_record
from backend.wireup.core.db_models import AgentMessage, AgentThread, BetaEvent, BetaFeedback, ChatMessage, User
from backend.wireup.admin.admin_routes import _wake_targets


@pytest.fixture()
def dossier_store(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'dossier.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def build():
        async with engine.begin() as conn:
            for table in (User.__table__, AgentThread.__table__, AgentMessage.__table__, BetaEvent.__table__, BetaFeedback.__table__):
                await conn.run_sync(lambda sync, t=table: t.create(sync))
            await conn.execute(text(
                "CREATE TABLE projects (id VARCHAR(32) PRIMARY KEY, user_id CHAR(36), name VARCHAR(255), "
                "board VARCHAR(50), revision INTEGER, created_at DATETIME, updated_at DATETIME)"
            ))
            await conn.run_sync(lambda sync: ChatMessage.__table__.create(sync))

    asyncio.run(build())
    return sessions, engine


def test_account_dossier_groups_chat_tools_errors_usage_and_events_per_tenant(dossier_store):
    sessions, engine = dossier_store
    account_id, other_id = uuid.uuid4(), uuid.uuid4()
    thread_id, other_thread_id = str(uuid.uuid4()), str(uuid.uuid4())
    now = datetime.now(timezone.utc)

    async def seed():
        async with sessions() as db:
            db.add_all([
                User(id=account_id, email="tester@example.com", password_hash="x", role="user"),
                User(id=other_id, email="other@example.com", password_hash="x", role="user"),
                AgentThread(id=thread_id, owner=f"user:{account_id}", title="Sensor project"),
                AgentThread(id=other_thread_id, owner=f"user:{other_id}", title="Private other chat"),
                AgentMessage(id="m1", thread_id=thread_id, role="assistant", text="Finished", model="test-model",
                             tools=[{"id": "t1", "name": "compile", "status": "error", "error": "missing library"}],
                             input_tokens=20, output_tokens=10, cost_usd=0.004, created_at=now),
                AgentMessage(id="m2", thread_id=other_thread_id, role="user", text="must not leak"),
                BetaEvent(user_id=account_id, event_name="api_failure", route="/api/demo/{id}",
                          properties={"status_code": 503}, created_at=now),
                BetaEvent(user_id=other_id, event_name="client_error", route="/other", properties={}),
                BetaFeedback(user_id=account_id, category="bug", message="Compile failed on my project", route="/project/:id"),
            ])
            await db.flush()
            await db.execute(text(
                "INSERT INTO projects (id,user_id,name,board,revision,created_at,updated_at) "
                "VALUES ('p1',:owner,'Sensor','arduino-uno',3,:now,:now)"
            ), {"owner": account_id.hex, "now": now.isoformat()})
            await db.execute(text(
                "INSERT INTO chat_messages (id,project_id,user_id,role,content,created_at) "
                "VALUES (:id,'p1',:owner,'user','wiring question',:now)"
            ), {"id": str(uuid.uuid4()), "owner": account_id.hex, "now": now.isoformat()})
            await db.commit()

    async def read():
        await seed()
        async with sessions() as db:
            record = await account_record(db, account_id)
            history = await thread_record(db, account_id, thread_id)
            with pytest.raises(HTTPException) as denied:
                await thread_record(db, account_id, other_thread_id)
            return record, history, denied.value.status_code

    record, history, denied_status = asyncio.run(read())
    assert record["account"]["email"] == "tester@example.com"
    assert record["overview"]["projects"] == 1
    assert record["overview"]["agent_threads"] == 1
    assert record["overview"]["project_chat_messages"] == 1
    assert record["usage"]["assistant_turns"] == 1
    assert record["usage"]["cost_usd"] == pytest.approx(0.004)
    assert record["projects"][0]["name"] == "Sensor"
    assert record["project_chat_messages"][0]["content"] == "wiring question"
    assert record["tool_usage"] == [{"name": "compile", "calls": 1}]
    assert any("missing library" in row["message"] for row in record["errors"])
    assert record["event_counts"] == {"api_failure": 1}
    assert not any(record["record_limits"].values())
    assert len(record["feedback"]) == 1
    assert history["messages"][0]["text"] == "Finished"
    assert denied_status == 404
    asyncio.run(engine.dispose())


def test_wake_target_list_uses_configured_https_origins_only(monkeypatch):
    monkeypatch.setenv("OPENCODE_BASE_URL", "https://agent.example.onrender.com")
    monkeypatch.setenv("REMOTE_COMPILE_URL", "http://localhost:8080")
    monkeypatch.setenv("SOFTWARE_BOX_URL", "https://user:pass@internal.example/path")
    monkeypatch.setenv("RENDER_WAKE_URLS", "Docs=https://docs.example.onrender.com,https://agent.example.onrender.com?token=bad")
    targets = _wake_targets()
    assert {item["url"] for item in targets} == {
        "https://agent.example.onrender.com/health",
        "https://docs.example.onrender.com/health",
    }
    assert len(targets) == 2
