"""Remote authentication against hosted backend.

The local agent verifies users against the hosted backend's /admin accounts,
but executes all MCP tools against the local WireUp backend.
"""

from __future__ import annotations

import httpx
from typing import Any

from fastapi import HTTPException, Request

from .admin import SESSION_COOKIE, Identity


async def verify_remote_session(cookie: str, remote_url: str) -> Identity | None:
    """Verify a session cookie against the hosted backend."""
    if not cookie or not remote_url:
        return None
    
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(
                f"{remote_url}/api/me",
                cookies={SESSION_COOKIE: cookie},
            )
            
            if response.status_code != 200:
                return None
            
            data = response.json()
            return Identity(
                id=str(data.get("id", "")),
                label=str(data.get("email", "")),
                admin=bool(data.get("admin", False)),
                email=str(data.get("email", "")),
                source="remote",
            )
    except Exception:
        return None


def build_remote_auth(remote_url: str):
    """Build auth dependencies that verify against hosted backend."""
    
    async def require_user(request: Request) -> Identity:
        cookie = request.cookies.get(SESSION_COOKIE, "")
        identity = await verify_remote_session(cookie, remote_url)
        
        if identity is None:
            raise HTTPException(
                status_code=401,
                detail="Sign in at the hosted agent to continue",
            )
        
        return identity
    
    async def require_admin(request: Request) -> Identity:
        identity = await require_user(request)
        if not identity.admin:
            raise HTTPException(
                status_code=403,
                detail="admin account required",
            )
        return identity
    
    return require_user, require_admin
