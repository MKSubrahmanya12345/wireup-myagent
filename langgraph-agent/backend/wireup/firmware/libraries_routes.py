"""Velxio-compatible `/api/libraries` endpoints for WireUp.

Adapted from `vendor/velxio/backend/app/api/routes/libraries.py` (GNU AGPLv3).
Routes library search, listing, installation, and uninstallation to either
local `arduino-cli` or the authenticated remote compiler (`REMOTE_COMPILE_URL`),
and optionally synchronizes a project's `libraries` manifest.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.security import HTTPBearer
from pydantic import BaseModel, Field
from starlette.requests import HTTPConnection

from backend.wireup.firmware.arduino_libraries import (
    library_manager,
    merge_library_manifests,
    normalize_lib_name,
    bare_lib_name,
)
from backend.wireup.hardware.hardware import fail, local_connection
from backend.wireup.accounts.hardware_auth import get_current_user_optional


class InstallLibraryRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    version: str | None = Field(default=None, max_length=32)
    project_id: str | None = Field(default=None, max_length=80)


class UninstallLibraryRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    project_id: str | None = Field(default=None, max_length=80)


async def _libraries_auth(connection: HTTPConnection, response: Response) -> None:
    if getattr(connection, "method", None) == "OPTIONS" or connection.scope.get("method") == "OPTIONS":
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return

    security = connection.scope.get("wireup.security", {})
    if security.get("production", False):
        scheme = HTTPBearer(auto_error=False)
        try:
            creds = await scheme(connection)
            if creds:
                from sqlalchemy import select
                from backend.wireup.core.auth import decode_access_token
                from backend.wireup.core.database import get_db
                from backend.wireup.core.db_models import User

                payload = decode_access_token(creds.credentials)
                user_id = payload.get("sub")
                if user_id:
                    async for db in get_db():
                        result = await db.execute(select(User).where(User.id == user_id))
                        user = result.scalar_one_or_none()
                        if user and user.is_active:
                            response.headers["Cache-Control"] = "no-store"
                            response.headers["Referrer-Policy"] = "no-referrer"
                            return
                        break
        except Exception:
            pass

    if not local_connection(connection):
        fail(403, "Library Manager API requires authentication or local-only access.")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"


def create_libraries_router(hardware_service) -> APIRouter:
    router = APIRouter(
        prefix="/api/libraries",
        tags=["libraries"],
        dependencies=[Depends(_libraries_auth)],
    )

    @router.get("/search")
    async def search_libraries(q: str = Query(..., min_length=1, max_length=120)):
        result = await library_manager.search_libraries(q)
        if not result.get("success"):
            raise HTTPException(status_code=502, detail=result.get("error") or "Failed to search Arduino libraries.")
        return result

    @router.get("/list")
    async def list_libraries():
        result = await library_manager.list_installed_libraries()
        if not result.get("success"):
            raise HTTPException(status_code=502, detail=result.get("error") or "Failed to list installed libraries.")
        return result

    @router.post("/install")
    async def install_library(
        request: InstallLibraryRequest,
        current_user=Depends(get_current_user_optional),
    ):
        try:
            result = await library_manager.install_library(request.name, request.version)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

        if result.get("success") and request.project_id:
            user_id = str(current_user.id) if current_user else None
            try:
                if user_id:
                    proj = await hardware_service.get_project_multitenant(request.project_id, user_id)
                    updated_libs = merge_library_manifests(
                        proj.get("libraries", []),
                        result.get("installed_libraries") or [request.name],
                    )
                    updated = await hardware_service.command_multitenant(
                        request.project_id,
                        "set_libraries",
                        {"libraries": updated_libs},
                        None,
                        user_id,
                    )
                else:
                    proj = hardware_service.get_project(request.project_id)
                    updated_libs = merge_library_manifests(
                        proj.get("libraries", []),
                        result.get("installed_libraries") or [request.name],
                    )
                    updated = await hardware_service.command(
                        request.project_id,
                        "set_libraries",
                        {"libraries": updated_libs},
                    )
                result["project_libraries"] = updated.get("libraries", updated_libs)
                result["project_revision"] = updated.get("revision")
            except HTTPException:
                pass
        return result

    @router.delete("/uninstall")
    async def uninstall_library(
        request: UninstallLibraryRequest,
        current_user=Depends(get_current_user_optional),
    ):
        try:
            result = await library_manager.uninstall_library(request.name)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

        if request.project_id:
            user_id = str(current_user.id) if current_user else None
            target_norm = normalize_lib_name(bare_lib_name(request.name))
            try:
                if user_id:
                    proj = await hardware_service.get_project_multitenant(request.project_id, user_id)
                    next_libs = [
                        lib for lib in proj.get("libraries", [])
                        if normalize_lib_name(bare_lib_name(lib)) != target_norm
                    ]
                    updated = await hardware_service.command_multitenant(
                        request.project_id,
                        "set_libraries",
                        {"libraries": next_libs},
                        None,
                        user_id,
                    )
                else:
                    proj = hardware_service.get_project(request.project_id)
                    next_libs = [
                        lib for lib in proj.get("libraries", [])
                        if normalize_lib_name(bare_lib_name(lib)) != target_norm
                    ]
                    updated = await hardware_service.command(
                        request.project_id,
                        "set_libraries",
                        {"libraries": next_libs},
                    )
                result["project_libraries"] = updated.get("libraries", next_libs)
                result["project_revision"] = updated.get("revision")
                # Removing from project manifest is an operation success even when the
                # global toolchain pre-baked the library in `/opt/arduino`.
                result["success"] = True
                result.pop("error", None)
            except HTTPException:
                pass
        return result

    return router
