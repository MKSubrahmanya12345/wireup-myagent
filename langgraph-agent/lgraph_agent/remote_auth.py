"""Remote authentication against the hosted WireUp service.

The local agent runs every tool against the local WireUp backend. The hosted
service is used only as the account/approval authority: the user signs in here,
we forward those credentials once to the hosted service, and then mint a local
signed cookie so the rest of the session stays on this machine.

The hosted token is kept inside the local cookie and re-checked occasionally so
an administrator disabling an account still takes effect. If the hosted service
is unreachable, a previously valid local session keeps working.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
from fastapi import HTTPException, Request

from .admin import SESSION_COOKIE, Identity, verify_session

# The hosted agent and the hosted backend use different cookie names.
REMOTE_COOKIE_NAMES = ("wireup_agent_session", "wireup_session")
REMOTE_LOGIN_PATHS = ("/api/login", "/api/auth/login")
REMOTE_ME_PATHS = ("/api/me", "/api/auth/me")
# Re-check the hosted account this often. Short enough that disabling a user
# takes effect quickly, long enough that normal chat traffic stays local.
REVALIDATE_SECONDS = 120
REVALIDATE_CACHE: dict[str, tuple[float, Identity | None]] = {}


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def issue_remote_session(
    secret: str,
    identity: Identity,
    upstream_token: str,
    upstream_cookie: str,
    hours: int,
) -> str:
    """Mint the local cookie, carrying the upstream token for re-checks."""
    now = int(time.time())
    payload = {
        "sub": identity.id,
        "email": identity.email,
        "admin": bool(identity.admin),
        "name": identity.label,
        "iat": now,
        "exp": now + int(hours) * 3600,
        "upstream": upstream_token,
        "upstream_cookie": upstream_cookie,
        "source": "remote",
    }
    body = _b64encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body}.{signature}"


def _identity_from_payload(payload: dict[str, Any]) -> Identity:
    email = str(payload.get("email") or "")
    return Identity(
        id=str(payload.get("sub") or ""),
        label=str(payload.get("name") or email),
        admin=bool(payload.get("admin", False)),
        email=email,
        source="remote",
    )


def _identity_from_user(user: dict[str, Any]) -> Identity:
    email = str(user.get("email") or "")
    role = str(user.get("role") or "").lower()
    return Identity(
        id=str(user.get("id") or ""),
        label=str(user.get("name") or user.get("full_name") or email),
        admin=bool(user.get("admin", False)) or role == "admin",
        email=email,
        source="remote",
    )


def _capture_cookie(response: httpx.Response) -> tuple[str, str]:
    """Return (cookie name, value) for the hosted session cookie."""
    for header in response.headers.get_list("set-cookie"):
        match = re.match(r"\s*([^=;\s]+)=([^;]*)", header)
        if match and match.group(1) in REMOTE_COOKIE_NAMES:
            return match.group(1), match.group(2)
    for name in REMOTE_COOKIE_NAMES:
        value = response.cookies.get(name)
        if value:
            return name, value
    return "", ""


@dataclass
class RemoteLogin:
    identity: Identity | None = None
    user: dict[str, Any] = field(default_factory=dict)
    upstream_token: str = ""
    upstream_cookie: str = ""
    error: str = ""
    status: int = 401


async def remote_login(email: str, password: str, remote_url: str) -> RemoteLogin:
    """Ask the hosted service whether this account may sign in."""
    if not remote_url:
        return RemoteLogin(error="Remote authentication URL is not configured.", status=503)
    last_error = "The hosted service rejected this sign-in."
    status = 401
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
            for path in REMOTE_LOGIN_PATHS:
                response = await client.post(
                    f"{remote_url}{path}",
                    json={"email": email, "password": password},
                )
                if response.status_code == 404:
                    continue
                if response.status_code != 200:
                    status = response.status_code
                    try:
                        detail = response.json().get("detail")
                    except Exception:
                        detail = ""
                    last_error = str(detail or f"Hosted sign-in failed (HTTP {response.status_code}).")
                    return RemoteLogin(error=last_error, status=status)
                data = response.json()
                user = data.get("user") if isinstance(data, dict) else None
                if not isinstance(user, dict):
                    return RemoteLogin(error="Hosted service returned no account.", status=502)
                identity = _identity_from_user(user)
                if not identity.id or not identity.email:
                    return RemoteLogin(error="Hosted service returned an incomplete account.", status=502)
                cookie_name, cookie_value = _capture_cookie(response)
                return RemoteLogin(
                    identity=identity,
                    user=user,
                    upstream_token=cookie_value,
                    upstream_cookie=cookie_name,
                    status=200,
                )
    except Exception as exc:
        return RemoteLogin(error=f"Could not reach the hosted service: {type(exc).__name__}", status=503)
    return RemoteLogin(error=last_error, status=status)


async def _check_upstream(payload: dict[str, Any], remote_url: str) -> Identity | None:
    """Re-validate the stored hosted token. Network failures keep the session."""
    token = str(payload.get("upstream") or "")
    cookie_name = str(payload.get("upstream_cookie") or "")
    local_identity = _identity_from_payload(payload)
    if not token or not cookie_name or not remote_url:
        # Sessions minted before this check existed stay valid until they expire.
        return local_identity

    cache_key = f"{cookie_name}:{token}"
    now = time.time()
    cached = REVALIDATE_CACHE.get(cache_key)
    if cached and cached[0] > now:
        return cached[1]

    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
            for path in REMOTE_ME_PATHS:
                response = await client.get(
                    f"{remote_url}{path}",
                    cookies={cookie_name: token},
                )
                if response.status_code == 404:
                    continue
                if response.status_code in (401, 403):
                    REVALIDATE_CACHE[cache_key] = (now + REVALIDATE_SECONDS, None)
                    return None
                if response.status_code != 200:
                    # Hosted service is reachable but unhealthy: do not lock the
                    # user out of their local app because of an upstream 5xx.
                    REVALIDATE_CACHE[cache_key] = (now + REVALIDATE_SECONDS, local_identity)
                    return local_identity
                data = response.json()
                if not isinstance(data, dict):
                    return local_identity
                identity = _identity_from_user(data)
                if not identity.id:
                    identity = local_identity
                REVALIDATE_CACHE[cache_key] = (now + REVALIDATE_SECONDS, identity)
                return identity
    except Exception:
        # Hosted service asleep or offline: keep the signed local session.
        REVALIDATE_CACHE[cache_key] = (now + REVALIDATE_SECONDS, local_identity)
        return local_identity
    return local_identity


def build_remote_auth(settings: Any, remote_url: str):
    """Auth dependencies for a local agent whose accounts live upstream."""

    async def require_user(request: Request) -> Identity:
        payload = verify_session(request.cookies.get(SESSION_COOKIE, ""), settings.admin_secret)
        if payload is None:
            raise HTTPException(
                status_code=401,
                detail="Sign in with the email and password your administrator gave you.",
            )
        identity = await _check_upstream(payload, remote_url)
        if identity is None:
            raise HTTPException(status_code=401, detail="This account is no longer approved.")
        return identity

    async def require_admin(request: Request) -> Identity:
        identity = await require_user(request)
        if not identity.admin:
            raise HTTPException(status_code=403, detail="admin account required")
        return identity

    return require_user, require_admin
