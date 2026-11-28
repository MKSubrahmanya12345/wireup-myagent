"""First-party beta telemetry ingestion and explicit tester feedback.

Telemetry intentionally stores route templates, coarse error fingerprints and
feature names only. It never accepts request bodies, prompt text, IP addresses,
stack traces, or arbitrary client properties.
"""

from __future__ import annotations

from datetime import datetime, timezone
import time
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.wireup.core.auth import get_current_user
from backend.wireup.core.database import AsyncSessionLocal, get_db
from backend.wireup.core.db_models import BetaEvent, BetaFeedback, User

router = APIRouter(prefix="/api/beta", tags=["beta feedback and telemetry"])


async def capture_api_issues(request: Request, call_next):
    """ASGI HTTP middleware that persists only selected reliability signals."""
    path = request.url.path
    if not path.startswith('/api/') or path.startswith('/api/beta/') or path == '/api/health':
        return await call_next(request)

    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        duration_ms = int((time.perf_counter() - started) * 1000)
        route = getattr(request.scope.get('route'), 'path', '/api/unmatched')
        await record_api_issue(
            user_id=getattr(request.state, 'telemetry_user_id', None),
            route=route,
            event_name='api_failure',
            status_code=500,
            duration_ms=duration_ms,
        )
        raise

    duration_ms = int((time.perf_counter() - started) * 1000)
    status_code = response.status_code
    event_name = None
    if status_code == 429:
        event_name = 'api_throttle'
    elif status_code >= 500:
        event_name = 'api_failure'
    elif duration_ms >= 5000:
        event_name = 'slow_request'

    if event_name:
        route = getattr(request.scope.get('route'), 'path', '/api/unmatched')
        await record_api_issue(
            user_id=getattr(request.state, 'telemetry_user_id', None),
            route=route,
            event_name=event_name,
            status_code=status_code,
            duration_ms=duration_ms,
        )
    return response

ClientEventName = Literal["session_started", "page_view", "feature_used", "client_error"]
FeatureName = Literal["software_workspace", "circuit_analysis_dc", "circuit_analysis_transient", "library_manager", "preflight_bom"]
FeedbackCategory = Literal["bug", "confusing", "idea", "other"]
FeedbackStatus = Literal["new", "reviewed", "planned", "fixed", "wont_fix"]
BETA_ROUTE_KEYS = {
    "/", "/login", "/projects", "/examples", "/agent", "/admin", "/about", "/assistant",
    "/project/:id", "/studio/:id", "/apps/:slug", "/chat/:id", "/other",
}


class BetaEventInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_name: ClientEventName
    event_id: UUID
    session_id: UUID
    route: str = Field(default="/", min_length=1, max_length=200)
    feature: FeatureName | None = None
    error_type: str | None = Field(default=None, max_length=80, pattern=r"^[A-Za-z][A-Za-z0-9_.-]*$")
    error_fingerprint: str | None = Field(default=None, max_length=64, pattern=r"^[a-f0-9]{16,64}$")

    @field_validator("route")
    @classmethod
    def route_must_be_a_redacted_route_key(cls, value: str) -> str:
        if value not in BETA_ROUTE_KEYS:
            raise ValueError("route must be one of the supported redacted route keys")
        return value


class BetaEventBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    events: list[BetaEventInput] = Field(min_length=1, max_length=25)


class BetaFeedbackInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: FeedbackCategory
    rating: int | None = Field(default=None, ge=1, le=5)
    message: str = Field(min_length=8, max_length=4000)
    route: str = Field(default="/", min_length=1, max_length=200)

    @field_validator("message")
    @classmethod
    def message_must_not_be_blank(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 8:
            raise ValueError("Please add a little more detail (at least 8 characters).")
        return value

    @field_validator("route")
    @classmethod
    def route_must_be_a_redacted_route_key(cls, value: str) -> str:
        if value not in BETA_ROUTE_KEYS:
            raise ValueError("route must be one of the supported redacted route keys")
        return value


@router.post("/events", status_code=202)
async def ingest_events(
    payload: BetaEventBatch,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int]:
    """Store a small, validated batch of privacy-minimized product events."""
    event_ids = [item.event_id for item in payload.events]
    existing = set(await db.scalars(
        select(BetaEvent.client_event_id).where(BetaEvent.client_event_id.in_(event_ids))
    ))
    accepted_ids = set(existing)
    events: list[BetaEvent] = []
    now = datetime.now(timezone.utc)
    for item in payload.events:
        if item.event_name == "feature_used" and not item.feature:
            raise HTTPException(422, "feature is required for feature_used events")
        if item.event_name != "feature_used" and item.feature:
            raise HTTPException(422, "feature is only valid for feature_used events")
        if item.event_name == "client_error" and not item.error_fingerprint:
            raise HTTPException(422, "error_fingerprint is required for client_error events")
        if item.event_name != "client_error" and (item.error_type or item.error_fingerprint):
            raise HTTPException(422, "error details are only valid for client_error events")
        if item.event_id in accepted_ids:
            continue
        accepted_ids.add(item.event_id)

        properties: dict[str, str] = {}
        if item.feature:
            properties["feature"] = item.feature
        if item.error_type:
            properties["error_type"] = item.error_type
        if item.error_fingerprint:
            properties["error_fingerprint"] = item.error_fingerprint
        events.append(BetaEvent(
            client_event_id=item.event_id,
            user_id=current_user.id,
            session_id=str(item.session_id),
            event_name=item.event_name,
            route=item.route,
            properties=properties,
            created_at=now,
        ))

    db.add_all(events)
    await db.commit()
    return {"accepted": len(events)}


@router.post("/feedback", status_code=201)
async def submit_feedback(
    payload: BetaFeedbackInput,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Save explicit beta feedback; users may submit only for their own account."""
    feedback = BetaFeedback(
        user_id=current_user.id,
        category=payload.category,
        rating=payload.rating,
        message=payload.message,
        route=payload.route,
        status="new",
    )
    db.add(feedback)
    await db.commit()
    return {"id": str(feedback.id), "status": feedback.status}


async def record_api_issue(
    *,
    user_id: UUID | None,
    route: str,
    event_name: Literal["api_failure", "api_throttle", "slow_request"],
    status_code: int,
    duration_ms: int,
) -> None:
    """Best-effort persistence for an API failure, throttle, or slow response."""
    try:
        async with AsyncSessionLocal() as db:
            db.add(BetaEvent(
                user_id=user_id,
                event_name=event_name,
                route=route[:200],
                properties={"status_code": status_code, "duration_ms": duration_ms},
            ))
            await db.commit()
    except Exception:
        # Telemetry storage must never turn a product request into an outage.
        import logging
        logging.getLogger("uvicorn.error").exception("Could not persist beta API telemetry")
