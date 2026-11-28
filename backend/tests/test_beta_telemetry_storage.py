"""Reliability-event storage and configured telemetry retention."""

import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.wireup.admin.beta_telemetry as beta_telemetry
from backend.wireup.core.db_models import BetaEvent, BetaFeedback, User
from fastapi import Request
from starlette.responses import Response
from backend.scripts import prune_beta_telemetry


def test_api_issue_middleware_records_only_selected_statuses(monkeypatch):
    recorded = []

    async def record(**event):
        recorded.append(event)

    monkeypatch.setattr(beta_telemetry, "record_api_issue", record)

    def request_for(path):
        scope = {
            "type": "http", "http_version": "1.1", "method": "GET", "path": path,
            "raw_path": path.encode(), "root_path": "", "scheme": "https", "query_string": b"",
            "headers": [], "server": ("api.test", 443), "client": ("192.0.2.1", 5000),
            "state": {"telemetry_user_id": None},
        }
        request = Request(scope)
        request.scope["route"] = type("Route", (), {"path": "/api/hardware/projects"})()
        return request

    async def unavailable(_request):
        return Response(status_code=503)

    response = asyncio.run(beta_telemetry.capture_api_issues(
        request_for("/api/hardware/projects"), unavailable,
    ))
    assert response.status_code == 503
    assert len(recorded) == 1
    assert recorded[0]["user_id"] is None
    assert recorded[0]["route"] == "/api/hardware/projects"
    assert recorded[0]["event_name"] == "api_failure"
    assert recorded[0]["status_code"] == 503
    assert recorded[0]["duration_ms"] >= 0

    async def health_error(_request):
        return Response(status_code=500)

    asyncio.run(beta_telemetry.capture_api_issues(request_for("/api/beta/events"), health_error))
    assert len(recorded) == 1


def test_api_issue_persistence_and_retention_pruning(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'telemetry.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def setup():
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: User.__table__.create(sync))
            await conn.run_sync(lambda sync: BetaEvent.__table__.create(sync))
            await conn.run_sync(lambda sync: BetaFeedback.__table__.create(sync))
        async with sessions() as db:
            tester = User(
                email="tester@example.com",
                password_hash="not-used",
                role="user",
                is_active=True,
            )
            db.add(tester)
            await db.flush()
            db.add_all([
                BetaEvent(user_id=tester.id, event_name="page_view", route="/old", properties={},
                          created_at=datetime.now(timezone.utc) - timedelta(days=45)),
                BetaFeedback(user_id=tester.id, category="bug", message="A sufficiently detailed old report.",
                             route="/old", status="new", created_at=datetime.now(timezone.utc) - timedelta(days=45)),
            ])
            await db.commit()

    monkeypatch.setattr(beta_telemetry, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(prune_beta_telemetry, "AsyncSessionLocal", sessions)
    monkeypatch.setenv("BETA_TELEMETRY_RETENTION_DAYS", "30")
    asyncio.run(setup())

    asyncio.run(beta_telemetry.record_api_issue(
        user_id=None,
        route="/api/demo/{project_id}",
        event_name="api_failure",
        status_code=503,
        duration_ms=6000,
    ))

    async def read():
        async with sessions() as db:
            events = list(await db.scalars(select(BetaEvent).order_by(BetaEvent.created_at)))
            feedback = list(await db.scalars(select(BetaFeedback)))
            return events, feedback

    events, feedback = asyncio.run(read())
    assert len(events) == 2
    issue = events[-1]
    assert issue.event_name == "api_failure"
    assert issue.route == "/api/demo/{project_id}"
    assert issue.properties == {"status_code": 503, "duration_ms": 6000}
    assert len(feedback) == 1

    assert asyncio.run(prune_beta_telemetry.prune()) == (1, 1)
    events, feedback = asyncio.run(read())
    assert len(events) == 1
    assert len(feedback) == 0
    asyncio.run(engine.dispose())
