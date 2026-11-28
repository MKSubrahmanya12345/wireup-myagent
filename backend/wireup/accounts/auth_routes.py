"""Authentication API routes.

WireUp is invite-only: an account exists either because an administrator
created it or because the visitor asked for access and an administrator
approved the email. Approval hands the account a shared, fixed password
(``Wireup123`` by default, see ``backend/account_access.py``) which the user
should change on first login.
"""

from datetime import datetime, timedelta, timezone
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import backend.wireup.accounts.account_access as account_access
import backend.wireup.accounts.budget as budget
from backend.wireup.accounts.account_access import login_blocked_detail
from backend.wireup.core.database import get_db
from backend.wireup.core.db_models import User
from backend.wireup.core.auth import (
    get_current_user,
    create_access_token,
    get_password_hash,
    validate_password,
    validate_email,
    verify_password,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginRequest(BaseModel):
    """Login credentials."""
    email: str = Field(..., max_length=255)
    password: str = Field(..., min_length=1, max_length=128)


class LoginResponse(BaseModel):
    """Login response with JWT token."""
    access_token: str
    token_type: str = "bearer"
    user: dict


class UserResponse(BaseModel):
    """User information response."""
    id: str
    email: str
    full_name: Optional[str]
    role: str
    is_active: bool
    created_at: str

    @classmethod
    def from_user(cls, user: User):
        """Create response from User model."""
        return cls(
            id=str(user.id),
            email=user.email,
            full_name=user.full_name,
            role=user.role,
            is_active=user.is_active,
            created_at=user.created_at.isoformat(),
        )


class AccessRequest(BaseModel):
    """A visitor asking for an account."""

    email: str = Field(..., max_length=255)
    full_name: Optional[str] = Field(None, max_length=255)
    note: Optional[str] = Field(None, max_length=1000)

    @field_validator('email')
    @classmethod
    def _clean(cls, value: str) -> str:
        return (value or '').strip()


class ChangePasswordRequest(BaseModel):
    """Replace the shared approval password with a private one."""

    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=8, max_length=128)


@router.post("/login", response_model=LoginResponse)
async def login(
    credentials: LoginRequest,
    db: AsyncSession = Depends(get_db)
):
    """
    Authenticate user and return JWT token.

    Returns:
        access_token: JWT token for subsequent requests
        user: User information
    """
    # Find user by email
    result = await db.execute(
        select(User).where(User.email == credentials.email)
    )
    user = result.scalar_one_or_none()

    # Verify credentials (pending accounts hold a random hash, so this also
    # fails closed for accounts that were never approved).
    if not user or not verify_password(credentials.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # An approved account can still be blocked by approval state or deactivation.
    blocked = login_blocked_detail(user)
    if blocked:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=blocked,
        )

    # Create access token
    access_token = create_access_token(
        data={"sub": str(user.id), "email": user.email, "role": user.role}
    )

    return LoginResponse(
        access_token=access_token,
        user=UserResponse.from_user(user).model_dump()
    )


@router.get("/me", response_model=UserResponse)
async def get_me(current_user: User = Depends(get_current_user)):
    """
    Get current authenticated user information.

    Requires valid JWT token in Authorization header.
    """
    return UserResponse.from_user(current_user)


@router.post("/logout")
async def logout(current_user: User = Depends(get_current_user)):
    """
    Logout current user.

    Note: With JWT tokens, logout is handled client-side by discarding the token.
    This endpoint exists for consistency and future token revocation features.
    """
    return {"message": "Successfully logged out"}


@router.post("/request-access", status_code=status.HTTP_202_ACCEPTED)
async def request_access(payload: AccessRequest, db: AsyncSession = Depends(get_db)):
    """Ask an administrator for an account.

    Always answers the same way for an email that already exists, so this
    endpoint cannot be used to enumerate which addresses have accounts.
    A re-request from a rejected account is recorded as pending again — the
    administrator sees the new request and can approve it.
    """

    email = payload.email.strip()
    try:
        validate_email(email)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    existing = (await db.execute(select(User).where(User.email == email))).scalars().first()
    if existing is not None:
        if existing.approval_status == account_access.REJECTED:
            existing.approval_status = account_access.PENDING
            existing.requested_at = _now()
            if payload.full_name and not existing.full_name:
                existing.full_name = payload.full_name
            await db.commit()
        return {
            "status": "pending",
            "email": email,
            "message": "Your request is with the WireUp administrator. They will approve it before you can sign in.",
        }

    account = User(
        email=email,
        # Unguessable, so a pending request can never be used to sign in.
        password_hash=get_password_hash(account_access.unusable_password()),
        full_name=payload.full_name,
        role="user",
        is_active=False,
        approval_status=account_access.PENDING,
        requested_at=_now(),
    )
    db.add(account)
    await db.commit()
    return {
        "status": "pending",
        "email": email,
        "message": "Your request is with the WireUp administrator. They will approve it before you can sign in.",
    }


@router.post("/change-password")
async def change_password(
    payload: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Replace the shared approval password with one only this user knows."""

    if not verify_password(payload.current_password, current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Current password is incorrect",
        )
    try:
        validate_password(payload.new_password)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if payload.new_password == payload.current_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Choose a password that is different from the one you were given",
        )

    current_user.password_hash = get_password_hash(payload.new_password)
    await db.commit()
    return {"message": "Password updated"}


@router.get("/budget")
async def my_budget(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """The signed-in account's own usage allowance (metered models only)."""

    return await budget.budget_state(db, current_user)


def _now() -> datetime:
    return datetime.now(timezone.utc)
