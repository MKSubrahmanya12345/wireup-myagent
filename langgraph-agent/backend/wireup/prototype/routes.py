from __future__ import annotations

import os
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select

from backend.wireup.accounts.hardware_auth import get_current_user_optional
from backend.wireup.core.database import AsyncSessionLocal
from backend.wireup.core.db_models import User
from backend.wireup.prototype import service
from backend.wireup.prototype.schemas import PrototypeCreateRequest, PrototypeRunCompleteRequest, PrototypeRunRequest, PrototypeUpdateRequest


router = APIRouter(prefix='/api/prototypes', tags=['prototypes'])


async def _resolve_user_id(user) -> str:
    if user is not None:
        return str(user.id)
    if os.getenv('WIREUP_DEPLOYMENT', '').strip().lower() == 'production':
        raise HTTPException(status_code=401, detail='Authentication required.')
    # Dev convenience: attach to first active user if present.
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(User).where(User.is_active == True).order_by(User.created_at.asc()))  # noqa: E712
        row = result.scalars().first()
        if row:
            return str(row.id)
    raise HTTPException(status_code=401, detail='No user account available. Create/login a user first.')


@router.get('/templates')
async def list_templates():
    return {'templates': service.list_templates()}


@router.post('/manifest')
async def export_manifest(payload: dict, request: Request, user=Depends(get_current_user_optional)):
    project_id = str(payload.get('project_id') or '').strip()
    if not project_id:
        raise HTTPException(status_code=400, detail='project_id is required.')
    user_id = await _resolve_user_id(user)
    return await service.build_manifest(project_id, user_id)

@router.get('')
async def list_prototypes(project_id: str | None = None, user=Depends(get_current_user_optional)):
    user_id = await _resolve_user_id(user)
    return {'prototypes': await service.list_prototypes(user_id, project_id)}


@router.post('')
async def create_prototype(payload: PrototypeCreateRequest, user=Depends(get_current_user_optional)):
    user_id = await _resolve_user_id(user)
    return await service.create_prototype(payload.project_id, user_id, payload.name, payload.template)


@router.get('/{prototype_id}')
async def get_prototype(prototype_id: str, user=Depends(get_current_user_optional)):
    user_id = await _resolve_user_id(user)
    return await service.get_prototype(prototype_id, user_id)


@router.patch('/{prototype_id}')
async def update_prototype(prototype_id: str, payload: PrototypeUpdateRequest, user=Depends(get_current_user_optional)):
    user_id = await _resolve_user_id(user)
    return await service.update_prototype(prototype_id, user_id, payload.model_dump(exclude_none=True))


@router.post('/{prototype_id}/refresh-manifest')
async def refresh_manifest(prototype_id: str, user=Depends(get_current_user_optional)):
    user_id = await _resolve_user_id(user)
    return await service.refresh_manifest(prototype_id, user_id)


@router.post('/{prototype_id}/suggest-mappings')
async def suggest_mappings(prototype_id: str, user=Depends(get_current_user_optional)):
    user_id = await _resolve_user_id(user)
    return await service.suggest_mappings_for_prototype(prototype_id, user_id)


@router.delete('/{prototype_id}')
async def delete_prototype(prototype_id: str, user=Depends(get_current_user_optional)):
    user_id = await _resolve_user_id(user)
    return await service.delete_prototype(prototype_id, user_id)


@router.post('/{prototype_id}/runs')
async def create_run(prototype_id: str, payload: PrototypeRunRequest, user=Depends(get_current_user_optional)):
    user_id = await _resolve_user_id(user)
    return await service.create_run(prototype_id, user_id, payload.scenario, payload.inputs, payload.assertions, payload.adapter_override)


@router.get('/{prototype_id}/runs')
async def list_runs(prototype_id: str, user=Depends(get_current_user_optional)):
    user_id = await _resolve_user_id(user)
    return {'runs': await service.list_runs(prototype_id, user_id)}


@router.post('/{prototype_id}/runs/{run_id}/complete')
async def complete_run(prototype_id: str, run_id: str, payload: PrototypeRunCompleteRequest, user=Depends(get_current_user_optional)):
    user_id = await _resolve_user_id(user)
    return await service.complete_run(prototype_id, run_id, user_id, payload.status, payload.observations, payload.logs)
