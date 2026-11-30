"""Authentication and authorization system using JWT tokens."""

import hashlib
import hmac
import ipaddress
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional
import bcrypt
from jose import JWTError, jwt
from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.wireup.core.database import get_db
from backend.wireup.core.db_models import User

PRIMARY_ADMIN_EMAIL = "admin@wireup.space"

# Browser sessions live in an HttpOnly cookie. The JWT inside is opaque to
# JavaScript and is never stored in localStorage or shown to the user.
SESSION_COOKIE = "wireup_session"

FORBIDDEN_JWT_SECRETS = frozenset({
    "wireup-secret-key-change-in-production-min-32-chars",
    "your-super-secret-jwt-key-change-this-in-production",
    "your-super-secret-key-here",
    "dev-secret-key-change-in-production-please",
    "changeme",
    "change-me",
    "secret",
    "password",
})

# Ephemeral per-process random secret used ONLY for local development/tests when
# JWT_SECRET_KEY is unset. Never predictable, never shared across restarts, and
# never permitted in production.
_EPHEMERAL_DEV_SECRET = secrets.token_urlsafe(48)


def get_jwt_secret(*, allow_ephemeral_dev: bool = True, required: bool = True) -> Optional[str]:
    """Return a validated JWT signing secret, failing closed in production."""
    raw = os.getenv("JWT_SECRET_KEY", "").strip()
    is_prod = os.getenv("WIREUP_DEPLOYMENT", "").strip().lower() == "production"

    if raw:
        if raw.lower() in FORBIDDEN_JWT_SECRETS or raw in FORBIDDEN_JWT_SECRETS:
            raise RuntimeError("JWT_SECRET_KEY uses a forbidden placeholder value. Generate a random 32+ character secret.")
        if is_prod and len(raw) < 32:
            raise RuntimeError("JWT_SECRET_KEY must be at least 32 characters in production.")
        return raw

    if is_prod:
        access_token = os.getenv("WIREUP_ACCESS_TOKEN", "").strip()
        if len(access_token) >= 32:
            # Cryptographic domain-separated fallback derived from the deployment's
            # private WIREUP_ACCESS_TOKEN when JWT_SECRET_KEY has not yet been set
            # separately, preventing both hardcoded-secret forgery and deploy downtime.
            return hmac.new(
                access_token.encode("utf-8"),
                b"wireup-jwt-signing-v1",
                hashlib.sha256,
            ).hexdigest()
        if required:
            raise RuntimeError("JWT_SECRET_KEY must be set in production.")
        return None
    if not allow_ephemeral_dev:
        return None

    return _EPHEMERAL_DEV_SECRET


def get_jwt_algorithm() -> str:
    return os.getenv("JWT_ALGORITHM", "HS256").strip() or "HS256"


def get_jwt_expire_hours() -> int:
    try:
        hours = int(os.getenv("JWT_EXPIRATION_HOURS", "24"))
    except ValueError:
        return 24
    return max(1, min(hours, 24 * 30))


# Security scheme. auto_error=False so we can tell apart "no credentials at
# all" from "the bearer is the deployment's shared ingress token", and answer
# both with a proper 401 instead of a bodyless 403.
security = HTTPBearer(auto_error=False)


def _shared_ingress_tokens() -> tuple[str, ...]:
    """Deployment-wide bearers that are NOT user identities."""

    return tuple(
        value
        for value in (
            os.getenv("WIREUP_ACCESS_TOKEN", "").strip(),
            os.getenv("WIREUP_MCP_TOKEN", "").strip(),
        )
        if value
    )


def _local_guest_allowed(request: Request) -> bool:
    """The embedded Studio guest is opt-in, loopback-only, and never production."""
    if os.getenv("WIREUP_DEPLOYMENT", "").strip().lower() == "production":
        return False
    if os.getenv("WIREUP_ALLOW_GUEST_TOKEN", "0").strip().lower() not in ("1", "true", "yes"):
        return False
    host = request.client.host if request.client else ""
    if host in ("testclient", "testserver", "localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def session_cookie_secure(request: Request) -> bool:
    """Secure cookies on HTTPS (including Render's TLS-terminating proxy)."""
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return (
        request.url.scheme == "https"
        or forwarded == "https"
        or os.getenv("WIREUP_COOKIE_SECURE", "").strip().lower() in ("1", "true", "yes", "on")
    )


def session_cookie_samesite() -> str:
    value = os.getenv("WIREUP_COOKIE_SAMESITE", "").strip().lower()
    if value in ("lax", "none", "strict"):
        return value
    # A hosted frontend on another origin needs None; local/desktop same-origin
    # usage stays on Lax unless explicitly overridden.
    origins = (item.strip() for item in os.getenv("WIREUP_ALLOWED_ORIGINS", "").split(","))
    return "none" if any(item.startswith("https://") for item in origins) else "lax"


def set_session_cookie(response: Response, request: Request, token: str) -> None:
    max_age = int(os.getenv("JWT_EXPIRATION_HOURS", "24") or 24) * 3600
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        secure=session_cookie_secure(request),
        samesite=session_cookie_samesite(),
        max_age=max(3600, max_age),
        path="/",
    )


def clear_session_cookie(response: Response, request: Request | None = None) -> None:
    response.delete_cookie(
        SESSION_COOKIE,
        path="/",
        samesite=session_cookie_samesite(),
        secure=session_cookie_secure(request) if request is not None else (
            os.getenv("WIREUP_COOKIE_SECURE", "").strip().lower() in ("1", "true", "yes", "on")
        ),
    )


def user_token_from_request(request: Request) -> Optional[str]:
    """Return the signed-in user's JWT from the HttpOnly session cookie.

    Header tokens are still accepted for non-browser API clients, but the
    browser never stores or sends a user-facing token itself.
    """

    try:
        cookie_token = (request.cookies.get(SESSION_COOKIE) or "").strip()
    except Exception:
        cookie_token = ""
    if cookie_token:
        return cookie_token

    authorization = (request.headers.get("authorization") or "").strip()
    candidate = ""
    if authorization.lower().startswith("bearer "):
        candidate = authorization[len("bearer "):].strip()

    shared = _shared_ingress_tokens()
    if candidate and any(hmac.compare_digest(candidate, token) for token in shared):
        # An ingress bearer is not a user: the identity rides alongside it.
        candidate = ""

    user_token = candidate or (request.headers.get("x-user-token") or "").strip()
    return user_token or None


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a plain password against its hash using bcrypt directly."""
    try:
        return bcrypt.checkpw(
            plain_password.encode("utf-8"),
            hashed_password.encode("utf-8"),
        )
    except Exception:
        return False


def get_password_hash(password: str) -> str:
    """Hash a password using bcrypt directly."""
    salt = bcrypt.gensalt()
    hashed = bcrypt.hashpw(password.encode("utf-8"), salt)
    return hashed.decode("utf-8")


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """Create a signed JWT access token."""
    try:
        secret = get_jwt_secret()
    except RuntimeError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(error),
        ) from error
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="JWT_SECRET_KEY must be configured on the server in production.",
        )

    to_encode = data.copy()
    expire = (
        datetime.now(timezone.utc) + expires_delta
        if expires_delta
        else datetime.now(timezone.utc) + timedelta(hours=get_jwt_expire_hours())
    )
    to_encode.update({"exp": expire, "iat": datetime.now(timezone.utc)})
    return jwt.encode(to_encode, secret, algorithm=get_jwt_algorithm())


def decode_access_token(token: str) -> dict:
    """Decode and validate a JWT token."""
    try:
        secret = get_jwt_secret()
    except RuntimeError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(error),
        ) from error
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        return jwt.decode(token, secret, algorithms=[get_jwt_algorithm()])
    except (JWTError, ValueError, TypeError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> User:
    """Get the current authenticated user from JWT token."""
    token = user_token_from_request(request) or (
        credentials.credentials if credentials else None
    )
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Embedded guest bypass: only the opt-in, loopback-only Studio Electron app
    # may use the fixed token. It is never accepted on a production deployment.
    if token == "guest-token" and _local_guest_allowed(request):
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        guest = User(
            id=uuid.uuid4(),
            email="guest@wireup.local",
            password_hash="",
            full_name="Guest",
            role="user",
            is_active=True,
            approval_status="approved",
            created_at=now,
            updated_at=now,
        )
        request.state.telemetry_user_id = None
        return guest

    payload = decode_access_token(token)

    user_id: str = payload.get("sub")
    if not isinstance(user_id, str) or not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        user_uuid = uuid.UUID(user_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    result = await db.execute(select(User).where(User.id == user_uuid))
    user = result.scalar_one_or_none()

    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Inactive user account",
        )

    # Available to the outer API-issue middleware after the handler returns;
    # this identity is server-verified from the database-backed JWT subject.
    request.state.telemetry_user_id = user.id
    return user


def is_primary_admin(user: User | None) -> bool:
    """Return true only for the explicitly designated platform administrator."""
    return bool(
        user
        and user.role == "admin"
        and user.email.strip().casefold() == PRIMARY_ADMIN_EMAIL
    )


async def require_admin(current_user: User = Depends(get_current_user)) -> User:
    """Require the single designated WireUp platform administrator."""
    if not is_primary_admin(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required",
        )
    return current_user


def validate_password(password: str) -> None:
    """Validate password meets security requirements."""
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters long")
    if len(password) > 128:
        raise ValueError("Password must be at most 128 characters long")


def validate_email(email: str) -> None:
    """Validate email format."""
    if not email or "@" not in email or "." not in email.split("@")[1]:
        raise ValueError("Invalid email format")
    if len(email) > 255:
        raise ValueError("Email too long")
