"""Authentication helpers and enhanced hardware service for multi-tenant support."""

from typing import Optional
import asyncio
from fastapi import Depends, HTTPException, status, Request
from sqlalchemy import select

from backend.wireup.core.database import AsyncSessionLocal
from backend.wireup.core.db_models import User
from backend.wireup.core.auth import decode_access_token, is_primary_admin, user_token_from_request
from backend.wireup.core.logging_config import get_logger
import os
import uuid

logger = get_logger('wireup.auth')


async def get_current_user_from_token(request: Request) -> Optional[User]:
    """
    Extract and validate user from JWT token.

    In production the ingress bearer token is the shared WIREUP_ACCESS_TOKEN, so
    the user JWT may arrive via the X-User-Token header instead. Accept either.
    Opens a short-lived DB session only when a valid user JWT is present so
    anonymous/MCP requests never check out Postgres pool connections or crash on
    transient database wake-ups.
    """
    # Parse Authorization and X-User-Token from the request itself. Agent routes
    # call this helper directly (rather than through Depends), so FastAPI does not
    # inject the HTTPBearer `credentials` parameter there. Relying on that value
    # silently discarded the browser's Authorization: Bearer <user JWT> and caused
    # 401s even though login and other authenticated APIs worked.
    user_token = user_token_from_request(request)

    if not user_token:
        return None

    try:
        payload = decode_access_token(user_token)
        user_id = (payload or {}).get("sub")
        if user_id is None:
            return None
        try:
            user_uuid = uuid.UUID(str(user_id))
        except (ValueError, AttributeError, TypeError):
            return None

        for attempt in range(2):
            try:
                async with AsyncSessionLocal() as db:
                    result = await db.execute(select(User).where(User.id == user_uuid))
                    user = result.scalar_one_or_none()
                    if user is None or not user.is_active:
                        return None
                    request.state.telemetry_user_id = user.id
                    return user
            except Exception as db_exc:
                if attempt == 0:
                    await asyncio.sleep(0.25)
                    continue
                logger.warning(f"Database unavailable while resolving JWT user: {db_exc}")
                return None
    except Exception as e:
        logger.debug(f"JWT authentication failed: {e}")
        return None


async def get_current_user_required(
    user: Optional[User] = Depends(get_current_user_from_token)
) -> User:
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def get_current_user_optional(
    request: Request,
    user: Optional[User] = Depends(get_current_user_from_token),
) -> Optional[User]:
    """Resolve an optional user in development; require one for tenant APIs in prod.

    Public hosted-app endpoints intentionally do not depend on this helper. The
    deployment ingress bearer only proves a request reached WireUp; it is never
    a tenant identity and must not grant access to owner-scoped project routes.
    """
    if user is None and os.getenv('WIREUP_DEPLOYMENT', '').strip().lower() == 'production':
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='A signed-in user account is required for this workspace feature.',
            headers={'WWW-Authenticate': 'Bearer'},
        )
    return user


def check_project_access(project: dict, user: User, operation: str = "access") -> None:
    project_user_id = project.get('_user_id') or project.get('user_id')
    if project_user_id:
        if str(user.id) != str(project_user_id) and not is_primary_admin(user):
            logger.warning(
                f"User {user.id} ({user.email}) attempted to {operation} "
                f"project {project.get('id')} owned by {project_user_id}"
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You don't have permission to access this project"
            )
