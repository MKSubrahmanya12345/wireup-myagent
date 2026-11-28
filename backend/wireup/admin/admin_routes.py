"""Admin API routes for user management."""

import asyncio
import json
import re
import os
import time
from datetime import datetime, timedelta, timezone
from typing import List, Literal, Optional
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import backend.wireup.accounts.account_access as account_access
import backend.wireup.accounts.budget as budget
from backend.wireup.accounts.account_record import account_record, iso, thread_record
from backend.wireup.core.auth import (
    PRIMARY_ADMIN_EMAIL,
    get_password_hash,
    require_admin,
    validate_email,
    validate_password,
)
from backend.wireup.core.database import get_db
from backend.wireup.core.db_models import BetaEvent, BetaFeedback, ChatMessage, Project, User
from backend.wireup.core.upstream_errors import upstream_http_error

router = APIRouter(prefix="/api/admin", tags=["admin"], dependencies=[Depends(require_admin)])


class CreateUserRequest(BaseModel):
    """Create a standard user; administrator grants are bootstrap-only.

    ``password`` is optional on purpose: the normal path is to add an email
    address and approve it, which hands the account the shared approval
    password (``Wireup123`` by default). Supplying a password creates the
    account with that password instead.
    """
    model_config = ConfigDict(extra="forbid")

    email: str = Field(..., max_length=255)
    password: Optional[str] = Field(None, min_length=8, max_length=128)
    full_name: Optional[str] = Field(None, max_length=255)
    # Lifetime USD ceiling for metered (AWS) usage: None = deployment default,
    # -1 = unlimited, 0 = no metered usage at all.
    budget_usd: Optional[float] = Field(None, ge=-1, le=1000000)


class UpdateUserRequest(BaseModel):
    """Update a user's profile, activation state, or password."""
    model_config = ConfigDict(extra="forbid")

    full_name: Optional[str] = Field(None, max_length=255)
    is_active: Optional[bool] = None
    password: Optional[str] = Field(None, min_length=8, max_length=128)


class BudgetUpdateRequest(BaseModel):
    """Set one account's lifetime metered-usage ceiling."""
    model_config = ConfigDict(extra="forbid")

    # None = deployment default, -1 = unlimited, 0 = no metered usage at all.
    budget_usd: Optional[float] = Field(None, ge=-1, le=1000000)


class UserListResponse(BaseModel):
    """Response for user list."""
    id: str
    email: str
    full_name: Optional[str]
    role: str
    is_active: bool
    created_at: str
    project_count: int
    approval_status: str
    approved_at: Optional[str] = None
    approved_by: Optional[str] = None
    requested_at: Optional[str] = None
    # Lifetime metered-usage budget. `budget_usd` is None when unlimited.
    budget_usd: Optional[float] = None
    unlimited: bool = False
    spent_usd: float = 0.0
    remaining_usd: Optional[float] = None
    percent_used: Optional[float] = None
    exhausted: bool = False
    prompts: int = 0
    spend_unavailable: bool = False

    @classmethod
    def from_user(cls, user: User, project_count: int = 0, budget_state: Optional[dict] = None):
        """Create response from User model."""
        state = budget_state or {}
        return cls(
            id=str(user.id),
            email=user.email,
            full_name=user.full_name,
            role=user.role,
            is_active=user.is_active,
            created_at=user.created_at.isoformat(),
            project_count=project_count,
            approval_status=(user.approval_status or account_access.APPROVED),
            approved_at=user.approved_at.isoformat() if user.approved_at else None,
            approved_by=user.approved_by,
            requested_at=user.requested_at.isoformat() if getattr(user, 'requested_at', None) else None,
            budget_usd=state.get('budget_usd'),
            unlimited=bool(state.get('unlimited')),
            spent_usd=float(state.get('spent_usd') or 0.0),
            remaining_usd=state.get('remaining_usd'),
            percent_used=state.get('percent_used'),
            exhausted=bool(state.get('exhausted')),
            prompts=int(state.get('prompts') or 0),
            spend_unavailable=bool(state.get('spend_unavailable')),
        )


class PlatformStatsResponse(BaseModel):
    """Platform-wide statistics."""
    total_users: int
    active_users: int
    total_projects: int
    total_chat_messages: int
    admin_users: int


@router.post("/users", status_code=status.HTTP_201_CREATED)
async def create_user(
    user_data: CreateUserRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """
    Create a new user (admin only).

    Validates the email, then either uses the supplied password or approves
    the account with the shared approval password. The account is approved and
    active immediately: adding an email here *is* the approval.
    """
    # Validate input
    try:
        validate_email(user_data.email)
        if user_data.password:
            validate_password(user_data.password)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )

    # Check if user already exists
    result = await db.execute(
        select(User).where(User.email == user_data.email)
    )
    existing_user = result.scalar_one_or_none()

    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="User with this email already exists",
        )

    password = user_data.password or account_access.approval_password()

    # Create new user
    new_user = User(
        email=user_data.email,
        password_hash=get_password_hash(password),
        full_name=user_data.full_name,
        role="user",
        is_active=True,
        approval_status=account_access.APPROVED,
        approved_at=datetime.now(timezone.utc),
        approved_by=admin.email,
        aws_budget_usd=None if user_data.budget_usd is None else float(user_data.budget_usd),
    )

    db.add(new_user)
    await db.commit()
    await db.refresh(new_user)

    return {
        "id": str(new_user.id),
        "email": new_user.email,
        "full_name": new_user.full_name,
        "role": new_user.role,
        "created_at": new_user.created_at.isoformat(),
        "approval_status": new_user.approval_status,
        # Handed back once, to the administrator who just created the account.
        "issued_password": password,
        "budget_usd": new_user.aws_budget_usd,
        "message": "User created and approved",
    }


@router.get("/users", response_model=List[UserListResponse])
async def list_users(
    skip: int = 0,
    limit: int = 100,
    status: Optional[str] = Query(default=None, description="Filter by approval status: approved | pending | rejected"),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """
    List all users with their project counts and live budget state (admin only).

    Supports pagination with skip and limit parameters, plus an approval-status
    filter so pending access requests can be triaged.
    """
    stmt = select(User).order_by(User.created_at.desc())
    if status:
        wanted = account_access.normalize_status(status)
        stmt = stmt.where(User.approval_status == wanted)
    result = await db.execute(stmt.offset(skip).limit(limit))
    users = result.scalars().all()

    # Get project counts and spend for each user
    response = []
    for user in users:
        project_count_result = await db.execute(
            select(func.count(Project.id)).where(Project.user_id == user.id)
        )
        project_count = project_count_result.scalar() or 0
        response.append(UserListResponse.from_user(
            user, project_count, await budget.budget_state(db, user),
        ))

    return response


@router.get("/users/{user_id}")
async def get_user(
    user_id: UUID,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """
    Get detailed information about a specific user (admin only).
    """
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )
    
    # Get user's project count
    project_count_result = await db.execute(
        select(func.count(Project.id)).where(Project.user_id == user.id)
    )
    project_count = project_count_result.scalar() or 0
    
    # Get user's recent projects
    projects_result = await db.execute(
        select(Project)
        .where(Project.user_id == user.id)
        .order_by(Project.updated_at.desc())
        .limit(10)
    )
    recent_projects = projects_result.scalars().all()
    
    return {
        "id": str(user.id),
        "email": user.email,
        "full_name": user.full_name,
        "role": user.role,
        "is_active": user.is_active,
        "created_at": user.created_at.isoformat(),
        "updated_at": user.updated_at.isoformat(),
        "project_count": project_count,
        "recent_projects": [
            {
                "id": p.id,
                "name": p.name,
                "board": p.board,
                "updated_at": p.updated_at.isoformat(),
            }
            for p in recent_projects
        ],
    }


@router.get("/users/{user_id}/record")
async def get_account_record(
    user_id: UUID,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict:
    """A single-tenant operator dossier, grouped by projects, chats, usage and issues."""
    return await account_record(db, user_id)


@router.get("/users/{user_id}/threads/{thread_id}")
async def get_account_thread(
    user_id: UUID,
    thread_id: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict:
    """Read full saved history only after matching the thread to this account."""
    return await thread_record(db, user_id, thread_id)


@router.get("/users/{user_id}/project-chats")
async def get_account_project_chats(
    user_id: UUID,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict:
    """Paginate all legacy project-chat turns belonging to one account."""
    exists = await db.execute(select(User.id).where(User.id == user_id))
    if exists.scalar_one_or_none() is None:
        raise HTTPException(status_code=404, detail="User not found")
    total = (await db.execute(
        select(func.count(ChatMessage.id)).where(ChatMessage.user_id == user_id)
    )).scalar() or 0
    rows = (await db.execute(
        select(ChatMessage).where(ChatMessage.user_id == user_id)
        .order_by(ChatMessage.created_at.desc()).offset(offset).limit(limit)
    )).scalars().all()
    return {
        "total": int(total), "offset": offset, "limit": limit,
        "messages": [{
            "id": str(row.id), "project_id": row.project_id, "role": row.role,
            "content": row.content, "created_at": iso(row.created_at),
        } for row in rows],
    }


@router.patch("/users/{user_id}")
async def update_user(
    user_id: UUID,
    updates: UpdateUserRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """
    Update user information (admin only).
    
    Can update: full_name, is_active status, and password. Role grants are bootstrap-only.
    """
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )
    
    # Update fields
    if updates.full_name is not None:
        user.full_name = updates.full_name
    
    if updates.is_active is not None:
        if (not updates.is_active
                and user.email.strip().casefold() == PRIMARY_ADMIN_EMAIL):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="The designated administrator cannot be deactivated here",
            )
        user.is_active = updates.is_active
        if not updates.is_active:
            # Deactivating an account must revoke its in-flight agent tool
            # sessions immediately, not after the short MCP owner-cache TTL.
            from backend.wireup.agent.mcp_http import clear_owner_cache
            clear_owner_cache()
    
    if updates.password is not None:
        try:
            validate_password(updates.password)
        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(e),
            )
        user.password_hash = get_password_hash(updates.password)
    
    await db.commit()
    await db.refresh(user)
    
    return {
        "id": str(user.id),
        "email": user.email,
        "full_name": user.full_name,
        "role": user.role,
        "is_active": user.is_active,
        "updated_at": user.updated_at.isoformat(),
        "message": "User updated successfully",
    }


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: UUID,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """
    Delete a user and all their data (admin only).
    
    Warning: This permanently deletes the user and all associated projects and chat history.
    """
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )
    
    # Prevent deleting yourself
    if user.id == admin.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot delete your own admin account",
        )
    
    await db.delete(user)
    await db.commit()
    # A deleted account's agent sessions must not survive the MCP owner cache.
    from backend.wireup.agent.mcp_http import clear_owner_cache
    clear_owner_cache()
    
    return {"message": f"User {user.email} deleted successfully"}


def _user_payload(user: User, state: dict, **extra) -> dict:
    return {
        "id": str(user.id),
        "email": user.email,
        "full_name": user.full_name,
        "role": user.role,
        "is_active": bool(user.is_active),
        "approval_status": user.approval_status,
        **state,
        **extra,
    }


@router.post("/users/{user_id}/approve")
async def approve_user(
    user_id: UUID,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Approve an account and hand it the shared approval password.

    Approving does three things at once, because that is the whole job:
    the account becomes active, its approval status flips to `approved`,
    and its password is reset to the fixed approval password the operator
    tells the person. The password is returned **once**, to this admin call
    only, and is never stored in plaintext anywhere.
    """

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    password = account_access.approve(user, admin=admin)
    await db.commit()
    await db.refresh(user)
    state = await budget.budget_state(db, user)
    return _user_payload(
        user,
        state,
        issued_password=password,
        message=f"{user.email} approved. Tell them to sign in with the approval password and change it.",
    )


@router.post("/users/{user_id}/reject")
async def reject_user(
    user_id: UUID,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Decline an access request (or revoke an already-approved account)."""

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if account_access.is_protected_admin(user):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The designated administrator cannot be rejected here",
        )

    account_access.reject(user, admin=admin)
    await db.commit()
    # Revoking access must also drop in-flight agent tool sessions.
    from backend.wireup.agent.mcp_http import clear_owner_cache
    clear_owner_cache()
    state = await budget.budget_state(db, user)
    return _user_payload(user, state, message=f"{user.email} rejected")


@router.patch("/users/{user_id}/budget")
async def set_user_budget(
    user_id: UUID,
    updates: BudgetUpdateRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Set an account's lifetime metered-usage ceiling.

    `budget_usd` is a TOTAL, never a top-up: setting 15 on an account that has
    already spent 5 leaves it 10 of headroom, not 20. Pass null to fall back to
    the deployment default (WIREUP_DEFAULT_BUDGET_USD) and -1 for unlimited.
    Spend is recomputed from the per-turn ledger on every read, so the admin
    panel is live the moment a turn finishes.
    """

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    user.aws_budget_usd = None if updates.budget_usd is None else float(updates.budget_usd)
    await db.commit()
    await db.refresh(user)
    state = await budget.budget_state(db, user)
    return _user_payload(user, state, message=f"Budget for {user.email} set to {state['budget_usd'] or 'unlimited'}")


@router.get("/budgets")
async def budget_overview(
    limit: int = Query(default=200, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Every account's ceiling and live spend in one payload."""

    return await budget.budget_rollup(db, limit=limit)


@router.get("/stats", response_model=PlatformStatsResponse)
async def get_platform_stats(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """
    Get platform-wide statistics (admin only).
    
    Returns counts for users, projects, and chat messages.
    """
    # Total users
    total_users_result = await db.execute(select(func.count(User.id)))
    total_users = total_users_result.scalar() or 0
    
    # Active users
    active_users_result = await db.execute(
        select(func.count(User.id)).where(User.is_active == True)
    )
    active_users = active_users_result.scalar() or 0
    
    # Admin users
    admin_users_result = await db.execute(
        select(func.count(User.id)).where(
            User.role == "admin",
            func.lower(User.email) == PRIMARY_ADMIN_EMAIL,
        )
    )
    admin_users = admin_users_result.scalar() or 0
    
    # Total projects
    total_projects_result = await db.execute(select(func.count(Project.id)))
    total_projects = total_projects_result.scalar() or 0
    
    # Total chat messages
    total_messages_result = await db.execute(select(func.count(ChatMessage.id)))
    total_messages = total_messages_result.scalar() or 0
    
    return PlatformStatsResponse(
        total_users=total_users,
        active_users=active_users,
        total_projects=total_projects,
        total_chat_messages=total_messages,
        admin_users=admin_users,
    )


# --- AI usage & cost -------------------------------------------------------
@router.get("/usage")
async def get_usage_stats(
    days: int = 30,
    recent: int = 25,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict:
    """Per-prompt / per-chat / per-project token usage and estimated cost.

    Both chat providers meter into the same ledger: OpenCode reports its own
    cost, AWS Bedrock reports exact Converse token usage priced from the
    list-price table. Figures are estimates for management, not billing.
    """

    import backend.wireup.accounts.usage_stats as usage_stats
    return await usage_stats.usage_summary(db, days=days, recent=recent)


class BetaFeedbackStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["new", "reviewed", "planned", "fixed", "wont_fix"]


def _iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


@router.get("/beta/summary")
async def get_beta_summary(
    days: int = Query(default=30, ge=1, le=90),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict:
    """Aggregated tester activity, top routes, user feedback, and product issues."""
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
    event_rows = await db.execute(
        select(BetaEvent.event_name, func.count(BetaEvent.id))
        .where(BetaEvent.created_at >= since)
        .group_by(BetaEvent.event_name)
    )
    event_counts = {name: count for name, count in event_rows.all()}

    route_rows = await db.execute(
        select(BetaEvent.route, func.count(BetaEvent.id))
        .where(BetaEvent.created_at >= since, BetaEvent.event_name == "page_view")
        .group_by(BetaEvent.route)
        .order_by(func.count(BetaEvent.id).desc())
        .limit(20)
    )
    top_routes = [{"route": route, "views": count} for route, count in route_rows.all()]

    active_result = await db.execute(
        select(func.count(func.distinct(BetaEvent.user_id))).where(
            BetaEvent.created_at >= since,
            BetaEvent.user_id.is_not(None),
        )
    )
    active_testers = active_result.scalar() or 0

    daily_rows = await db.execute(
        select(
            func.date(BetaEvent.created_at),
            func.count(func.distinct(BetaEvent.user_id)),
            func.count(BetaEvent.id),
        )
        .where(BetaEvent.created_at >= since, BetaEvent.user_id.is_not(None))
        .group_by(func.date(BetaEvent.created_at))
        .order_by(func.date(BetaEvent.created_at))
    )
    daily = [
        {"date": str(day), "active_testers": users, "events": events}
        for day, users, events in daily_rows.all()
    ]

    feedback_new_result = await db.execute(
        select(func.count(BetaFeedback.id)).where(
            BetaFeedback.created_at >= since,
            BetaFeedback.status == "new",
        )
    )
    new_feedback_count = feedback_new_result.scalar() or 0

    feedback_rows = await db.execute(
        select(BetaFeedback, User.email, User.full_name)
        .join(User, User.id == BetaFeedback.user_id)
        .where(BetaFeedback.created_at >= since)
        .order_by(BetaFeedback.created_at.desc())
        .limit(100)
    )
    feedback = [
        {
            "id": str(item.id),
            "user_id": str(item.user_id),
            "user_name": full_name or email,
            "category": item.category,
            "rating": item.rating,
            "message": item.message,
            "route": item.route,
            "status": item.status,
            "created_at": _iso_utc(item.created_at),
        }
        for item, email, full_name in feedback_rows.all()
    ]

    issue_names = ("client_error", "api_failure", "api_throttle", "slow_request")
    issue_rows = await db.execute(
        select(BetaEvent, User.email, User.full_name)
        .outerjoin(User, User.id == BetaEvent.user_id)
        .where(
            BetaEvent.created_at >= since,
            BetaEvent.event_name.in_(issue_names),
        )
        .order_by(BetaEvent.created_at.desc())
        .limit(100)
    )
    issues = [
        {
            "id": str(item.id),
            "event_name": item.event_name,
            "route": item.route,
            "properties": item.properties or {},
            "user_name": full_name or email or "Anonymous / not identified",
            "created_at": _iso_utc(item.created_at),
        }
        for item, email, full_name in issue_rows.all()
    ]

    return {
        "days": days,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "active_testers": active_testers,
        "page_views": event_counts.get("page_view", 0),
        "sessions_started": event_counts.get("session_started", 0),
        "feature_uses": event_counts.get("feature_used", 0),
        "client_errors": event_counts.get("client_error", 0),
        "api_failures": event_counts.get("api_failure", 0),
        "api_throttles": event_counts.get("api_throttle", 0),
        "slow_requests": event_counts.get("slow_request", 0),
        "new_feedback_count": new_feedback_count,
        "event_counts": event_counts,
        "top_routes": top_routes,
        "daily": daily,
        "feedback": feedback,
        "issues": issues,
    }


_WAKE_ENV_TARGETS = (
    ("OPENCODE_BASE_URL", "Agent box / relay"),
    ("RELAY_URL", "Model relay"),
    ("REMOTE_COMPILE_URL", "Firmware compiler"),
    ("SOFTWARE_BOX_URL", "Software runner"),
    ("REMOTE_SIMULATION_URL", "ESP32 simulator"),
)


def _wake_targets() -> list[dict[str, str]]:
    """Collect only operator-configured service origins; never accept browser URLs."""
    candidates: list[tuple[str, str]] = [
        (label, os.getenv(variable, "").strip().strip("\\\"'"))
        for variable, label in _WAKE_ENV_TARGETS
    ]
    for item in os.getenv("RENDER_WAKE_URLS", "").split(","):
        value = item.strip().strip("\\\"'")
        if not value:
            continue
        if "=" in value:
            label, value = value.split("=", 1)
            candidates.append((label.strip()[:80] or "Extra Render service", value.strip()))
        else:
            candidates.append(("Extra Render service", value))

    targets: dict[str, dict[str, str]] = {}
    for label, raw in candidates:
        if not raw:
            continue
        try:
            parsed = urlsplit(raw)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                    or parsed.query or parsed.fragment or parsed.port not in (None, 443)):
                continue
            base = urlunsplit(("https", parsed.netloc, parsed.path.rstrip("/"), "", ""))
            target_url = f"{base}/health"
            targets.setdefault(target_url, {"label": label, "url": target_url})
        except ValueError:
            continue
    return list(targets.values())


# A Render Free web service sleeps after ~15 minutes idle, and a Docker service
# needs 35-60s to boot before it can answer anything. The edge answers 502 with
# its own HTML page the whole time, so a single probe reports a healthy service
# as "0/N healthy" every time it is cold. Probe, wait, probe again.
TRANSIENT_WAKE_STATUSES = frozenset({500, 502, 503, 504})
_WAKE_BUDGET_MESSAGE = (
    "Not checked: the wake budget was spent cold-starting earlier services. Press Wake Render again."
)

# Captured before tests monkeypatch httpx.AsyncClient: when a suite swaps in a
# fake transport we do not want real multi-second cold-start waits.
_DEFAULT_ASYNC_CLIENT = httpx.AsyncClient


def _wake_delays() -> tuple[float, ...]:
    """Delays between probes of the *same* service, shared with the other bridges."""
    raw = (os.getenv("RENDER_WAKE_DELAYS") or os.getenv("WIREUP_REMOTE_WAKE_DELAYS") or "").strip()
    if raw:
        parsed: list[float] = []
        for piece in raw.split(","):
            try:
                value = float(piece.strip())
            except ValueError:
                continue
            if value >= 0:
                parsed.append(value)
        return tuple(parsed)
    if httpx.AsyncClient is not _DEFAULT_ASYNC_CLIENT:
        return ()
    return (2.0, 4.0, 6.0, 8.0, 10.0, 10.0)


def _wake_budget() -> float:
    """Total wall-clock budget for one admin click, kept well under proxy timeouts."""
    raw = (os.getenv("RENDER_WAKE_BUDGET_SECONDS") or "").strip()
    if raw:
        try:
            return max(15.0, float(raw))
        except ValueError:
            pass
    return 90.0


@router.post("/services/wake")
async def wake_render_services(admin: User = Depends(require_admin)) -> dict:
    """Wake and probe configured Render health endpoints, one origin at a time."""
    targets = _wake_targets()
    if not targets:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="No service URLs are configured. Set the service URL environment variables or RENDER_WAKE_URLS.",
        )

    timeout = httpx.Timeout(12.0, connect=5.0)
    delays = _wake_delays()
    deadline = time.monotonic() + _wake_budget()

    async def probe(client: httpx.AsyncClient, target: dict[str, str]) -> dict:
        attempts = 0
        last_status: int | None = None
        last_message = "No response from the service yet; retry in a moment."

        def result(awake: bool, message: str, status_code: int | None) -> dict:
            return {"service": target["label"], "status": status_code, "awake": awake,
                    "message": message, "attempts": attempts}

        for index in range(len(delays) + 1):
            if index:
                await asyncio.sleep(min(delays[index - 1], max(0.0, deadline - time.monotonic())))
            if time.monotonic() >= deadline:
                break
            attempts += 1
            # Never let one probe overrun the click budget by a full request timeout.
            attempt_timeout = max(1.0, min(12.0, deadline - time.monotonic()))
            try:
                response = await client.get(
                    target["url"],
                    timeout=attempt_timeout,
                    headers={"accept": "application/json", "user-agent": "WireUp-Render-Wake/1.0"},
                )
            except httpx.TimeoutException:
                last_status = None
                last_message = "Timed out while waking (the instance may still be booting); retry in a moment."
                continue
            except httpx.HTTPError as error:
                last_status = None
                last_message = f"Could not reach service: {type(error).__name__}."
                continue

            if 200 <= response.status_code < 400:
                return result(True, "Healthy", response.status_code)
            last_status = response.status_code
            last_message = upstream_http_error(
                target["label"], response.status_code, response.headers, response.content,
            )
            if response.status_code not in TRANSIENT_WAKE_STATUSES:
                break  # A 401/403/404 needs an operator fix, not another wait.

        if not attempts:
            return result(False, _WAKE_BUDGET_MESSAGE, None)
        if attempts > 1 and last_status is not None:
            last_message = f"{last_message} Still failing after {attempts} probes."
        return result(False, last_message, last_status)

    # Do not burst health requests at several public Render origins at once;
    # that can trip shared edge rate limits just as the services are waking.
    services = []
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as client:
        for index, target in enumerate(targets):
            if time.monotonic() >= deadline:
                services.append({
                    "service": target["label"], "status": None, "awake": False, "attempts": 0,
                    "message": _WAKE_BUDGET_MESSAGE,
                })
                continue
            services.append(await probe(client, target))
            if index + 1 < len(targets):
                await asyncio.sleep(0.5)
    return {
        "services": services,
        "awake": sum(bool(item["awake"]) for item in services),
        "total": len(services),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


@router.patch("/beta/feedback/{feedback_id}")
async def update_beta_feedback_status(
    feedback_id: UUID,
    update_data: BetaFeedbackStatusUpdate,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, str]:
    result = await db.execute(select(BetaFeedback).where(BetaFeedback.id == feedback_id))
    feedback = result.scalar_one_or_none()
    if feedback is None:
        raise HTTPException(status_code=404, detail="Feedback item not found")
    feedback.status = update_data.status
    await db.commit()
    return {"id": str(feedback.id), "status": feedback.status}


# --- AWS Bedrock configuration & diagnostics -------------------------------
class BedrockCredentialsRequest(BaseModel):
    """Runtime Bedrock credentials, so a key can be plugged in without a redeploy.

    Every field is optional: only the ones present are written. `clear: true`
    removes the runtime override (falling back to Render env / env files).
    """

    model_config = ConfigDict(extra="forbid")

    region: Optional[str] = Field(None, max_length=64)
    bearer_token: Optional[str] = Field(None, max_length=4096)
    access_key_id: Optional[str] = Field(None, max_length=256)
    secret_access_key: Optional[str] = Field(None, max_length=512)
    session_token: Optional[str] = Field(None, max_length=8192)
    clear: bool = False


@router.get("/bedrock/diagnostics")
async def bedrock_diagnostics(
    probe: bool = Query(default=False),
    model: Optional[str] = Query(default=None, max_length=200),
    values: bool = Query(default=False),
    admin: User = Depends(require_admin),
) -> dict:
    """Full Bedrock config report (admin). Same shape as the agent endpoint,
    plus process/deployment identity for Render debugging."""

    import backend.wireup.agent.bedrock_provider as bedrock_provider

    report = bedrock_provider.diagnostics(include_values=values)
    report["via"] = "admin"
    report["admin"] = admin.email
    if probe:
        report["probe"] = await bedrock_provider.probe(model)
    return report


@router.post("/bedrock/credentials")
async def set_bedrock_credentials(
    payload: BedrockCredentialsRequest,
    admin: User = Depends(require_admin),
) -> dict:
    """Write Bedrock credentials to the runtime override file (no redeploy).

    This is one of several supported plug-in points: the process environment
    (and its aliases), an env/secret file, or this runtime file. Values are
    cleaned (quotes/whitespace/`Bearer `) before being stored with mode 0600 and
    the provider's cached clients are dropped so the very next turn uses them.
    """

    import backend.wireup.agent.bedrock_env as bedrock_env
    import backend.wireup.agent.bedrock_provider as bedrock_provider

    if payload.clear:
        removed = bedrock_env.clear_runtime_config()
        bedrock_provider._clients.clear()
        bedrock_provider._sessions.clear()
        return {"ok": True, "cleared": removed,
                "diagnostics": bedrock_provider.diagnostics()}

    fields = {
        "region": payload.region,
        "bearer": payload.bearer_token,
        "access_key": payload.access_key_id,
        "secret_key": payload.secret_access_key,
        "session_token": payload.session_token,
    }
    cleaned: dict[str, str] = {}
    for field, value in fields.items():
        if value is None:
            continue
        normalised, _, problem = bedrock_env.clean(value, field=field)
        if not normalised:
            raise HTTPException(
                status_code=422,
                detail=f"{field} was empty or a placeholder after normalising "
                       f"({problem or 'nothing left to store'}).",
            )
        cleaned[field] = normalised
    if not cleaned:
        raise HTTPException(status_code=422, detail="No credential fields supplied.")

    bedrock_env.write_runtime_config(cleaned, updated_by=admin.email)
    bedrock_provider._clients.clear()
    bedrock_provider._sessions.clear()
    report = bedrock_provider.diagnostics()
    return {
        "ok": bool(report.get("configured")),
        "stored": sorted(cleaned),
        "path": str(bedrock_env.runtime_config_path()),
        "caveat": (
            "Runtime credentials live in the instance filesystem: they vanish on "
            "redeploy/restart. Move them into Render env vars once they work."
        ),
        "diagnostics": report,
    }


@router.delete("/bedrock/credentials")
async def delete_bedrock_credentials(admin: User = Depends(require_admin)) -> dict:
    """Remove the runtime override file (falls back to env / env files)."""

    import backend.wireup.agent.bedrock_env as bedrock_env
    import backend.wireup.agent.bedrock_provider as bedrock_provider

    removed = bedrock_env.clear_runtime_config()
    bedrock_provider._clients.clear()
    bedrock_provider._sessions.clear()
    return {"ok": True, "removed": removed, "diagnostics": bedrock_provider.diagnostics()}


@router.api_route('/agent-box/terminal', methods=['POST'])
@router.api_route('/agent-box/terminal/{session}', methods=['DELETE'])
@router.api_route('/agent-box/terminal/{session}/{action}', methods=['GET', 'POST'])
async def agent_box_terminal(request: Request, session: str = '', action: str = '',
                             admin: User = Depends(require_admin)):
    """Admin-authenticated relay for an actual PTY on the chat's agent box."""
    from backend.wireup.agent.agent_box import _base_url

    if session and not re.fullmatch(r'[A-Za-z0-9_-]{32,64}', session):
        raise HTTPException(400, 'Invalid session')
    if action and action not in ('input', 'output', 'resize'):
        raise HTTPException(404, 'Unknown terminal action')
    if ((action == 'output' and request.method != 'GET')
            or (action in ('input', 'resize') and request.method != 'POST')):
        raise HTTPException(405, 'Invalid method')
    base = _base_url()
    password = (os.getenv('OPENCODE_SERVER_PASSWORD') or '').strip()
    if not base or not password:
        raise HTTPException(503, 'Agent box URL or operator password is not configured')
    body = await request.body() if request.method == 'POST' else None
    if request.method == 'POST' and not session:
        # Create the OpenCode session FIRST and persist its owner before the
        # TUI can invoke any MCP tool. Never trust a browser-supplied session ID.
        import backend.wireup.agent.agent_threads as agent_threads
        import backend.wireup.agent.agent_box as agent_box
        thread = await agent_threads.create_thread(f'user:{admin.id}', 'Admin terminal')
        if thread is None:
            raise HTTPException(503, 'Project binding requires the conversation database')
        box_session = await agent_box._open_session('Admin terminal', raise_auth=True)
        if not box_session:
            await agent_threads.delete_thread(thread['id'], f'user:{admin.id}')
            raise HTTPException(503, 'Could not create an OpenCode session on the agent box')
        await agent_threads.set_box_session(thread['id'], box_session)
        saved = await agent_threads.load_thread(thread['id'], f'user:{admin.id}')
        if saved is None or saved.box_session_id != box_session:
            await agent_threads.delete_thread(thread['id'], f'user:{admin.id}')
            raise HTTPException(503, 'Could not persist the WireUp account binding')
        body = json.dumps({'opencode_session_id': box_session}).encode()
    path = '/operator/terminal' + (f'/{session}' if session else '') + (f'/{action}' if action else '')
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            upstream = await client.request(request.method, base + path,
                content=body,
                headers={'Authorization': f'Bearer {password}', 'Content-Type': 'application/json'})
        if upstream.status_code >= 400:
            raise HTTPException(upstream.status_code, 'Agent box terminal unavailable')
        return upstream.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, 'Cannot reach agent box terminal') from exc


@router.get('/agent-box/mcp-diagnostics')
async def agent_box_mcp_diagnostics():
    """Compare the backend's real tool catalog to OpenCode's MCP connection state."""
    from backend.wireup.agent.agent_box import _base_url, _new_client, _api_data
    from backend.wireup.agent.mcp_tools import TOOL_DEFINITIONS

    report = {
        'backend_tool_count': len(TOOL_DEFINITIONS),
        'backend_example_tools': [tool['name'] for tool in TOOL_DEFINITIONS
                                  if tool['name'] in ('status', 'select_project', 'search_components', 'add_component')],
        'box_configured': bool(_base_url()),
        'wireup_status': 'unknown',
    }
    if not _base_url():
        return report
    try:
        async with _new_client(timeout=12.0) as client:
            response = await client.get('/api/mcp')
        if response.status_code != 200:
            report['wireup_status'] = f'OpenCode MCP inventory returned HTTP {response.status_code}'
            return report
        # This probe runs inside the box with its own MCP URL and token. A
        # backend-local tool count alone cannot prove the remote link works.
        try:
            async with httpx.AsyncClient(timeout=18, follow_redirects=False) as probe:
                check = await probe.get(_base_url() + '/operator/mcp-check', headers={
                    'Authorization': f'Bearer {os.getenv("OPENCODE_SERVER_PASSWORD", "").strip()}'})
            if check.status_code == 200:
                report['remote_tools'] = check.json()
            else:
                report['remote_tools'] = {'connected': False, 'error': f'Agent-box MCP check returned HTTP {check.status_code}'}
        except (httpx.HTTPError, ValueError):
            report['remote_tools'] = {'connected': False, 'error': 'Could not probe MCP from agent box'}
        servers = _api_data(response.json())
        if isinstance(servers, list):
            wireup = next((item for item in servers if isinstance(item, dict)
                           and item.get('name') == 'wireup'), None)
        elif isinstance(servers, dict):
            wireup = servers.get('wireup')
        else:
            wireup = None
        report['wireup_status'] = str(wireup.get('status', 'unknown')) if isinstance(wireup, dict) else 'not registered in OpenCode'
        if isinstance(wireup, dict) and wireup.get('error'):
            report['connection_error'] = str(wireup['error'])[:300]
    except (httpx.HTTPError, ValueError):
        report['wireup_status'] = 'could not reach OpenCode MCP inventory'
    return report
