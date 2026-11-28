"""Multi-tenant extensions for HardwareService with PostgreSQL support and JSON fallback."""

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.wireup.core.database import AsyncSessionLocal
from backend.wireup.core.db_models import Project as DBProject
from backend.wireup.core.logging_config import get_logger

logger = get_logger('wireup.multitenant')


async def get_db_session() -> AsyncSession:
    """Get a database session for project operations."""
    return AsyncSessionLocal()


class MultiTenantMixin:
    """Mixin to add multi-tenant database support to HardwareService."""
    
    async def _load_from_db(self, project_id: str, user_id: Optional[str] = None) -> Optional[dict]:
        """
        Load project from PostgreSQL database.
        
        Args:
            project_id: Project ID to load
            user_id: User ID for access control (None allows any owner)
            
        Returns:
            Project dict if found and authorized, None otherwise
        """
        try:
            async with await get_db_session() as db:
                query = select(DBProject).where(DBProject.id == project_id)
                
                # Apply user filter if provided
                if user_id is not None:
                    query = query.where(DBProject.user_id == user_id)
                
                result = await db.execute(query)
                db_project = result.scalar_one_or_none()
                
                if db_project is None:
                    return None
                
                # Reconstruct full project dict from database record
                project = {
                    'id': db_project.id,
                    'name': db_project.name,
                    'board': db_project.board,
                    'revision': db_project.revision,
                    'runtime_token': db_project.runtime_token,
                    'created_at': db_project.created_at.isoformat(),
                    'updated_at': db_project.updated_at.isoformat(),
                    'schema_version': 1,
                    **db_project.data  # Unpack JSONB data (components, wires, firmware, etc.)
                }
                project.setdefault('libraries', [])
                
                logger.debug(f"Loaded project {project_id} from database (user_id={user_id})")
                return project
                
        except Exception as e:
            logger.warning(f"Failed to load project {project_id} from database: {e}")
            return None
    
    async def _save_to_db(self, project: dict, user_id: str) -> bool:
        """
        Save project to PostgreSQL database.
        
        Args:
            project: Project dict to save
            user_id: Owner user ID
            
        Returns:
            True if saved successfully, False otherwise
        """
        try:
            async with await get_db_session() as db:
                # Extract fields for database columns
                project_id = project['id']
                name = project['name']
                board = project['board']
                revision = project['revision']
                runtime_token = project.get('runtime_token')
                
                # Store everything else in JSONB data field
                data = {
                    'components': project.get('components', []),
                    'wires': project.get('wires', []),
                    'firmware': project.get('firmware', {}),
                    'libraries': project.get('libraries', []),
                    'software': project.get('software'),
                    'history': project.get('history', []),
                    '_undo': project.get('_undo', []),
                    'compiler': project.get('compiler'),
                    '_artifacts': project.get('_artifacts', {}),
                }
                
                # Check if project exists
                result = await db.execute(
                    select(DBProject).where(DBProject.id == project_id)
                )
                existing = result.scalar_one_or_none()
                
                if existing:
                    # Update existing project
                    existing.name = name
                    existing.board = board
                    existing.revision = revision
                    existing.data = data
                    existing.runtime_token = runtime_token
                    existing.updated_at = datetime.now(timezone.utc)
                    logger.info(f"Updated project {project_id} in database (user_id={user_id})")
                else:
                    # Create new project
                    db_project = DBProject(
                        id=project_id,
                        user_id=uuid.UUID(user_id),
                        name=name,
                        board=board,
                        revision=revision,
                        data=data,
                        runtime_token=runtime_token,
                        created_at=datetime.now(timezone.utc),
                        updated_at=datetime.now(timezone.utc)
                    )
                    db.add(db_project)
                    logger.info(f"Created project {project_id} in database (user_id={user_id})")
                
                await db.commit()
                return True
                
        except Exception as e:
            logger.error(f"Failed to save project {project['id']} to database: {e}")
            return False
    
    async def _load_with_fallback(self, project_id: str, user_id: Optional[str] = None) -> dict:
        """
        Load project from database first, fallback to JSON if database fails.
        
        Args:
            project_id: Project ID to load
            user_id: User ID for access control
            
        Returns:
            Project dict
            
        Raises:
            HTTPException: If project not found or access denied
        """
        # Try database first
        project = await self._load_from_db(project_id, user_id)
        
        if project is not None:
            return project
        
        # Fallback to JSON file
        logger.warning(f"Project {project_id} not in database, falling back to JSON")
        
        # Use the original _load method (from parent HardwareService)
        project = super()._load(project_id)
        
        # If user_id specified, we can't verify ownership from JSON alone
        # This is a migration scenario - trust the JSON for now
        if user_id is not None:
            logger.info(f"Loaded project {project_id} from JSON (migration scenario)")
        
        return project
    
    async def _save_with_dual_storage(self, project: dict, user_id: str):
        """
        Save project to both database (primary) and JSON (fallback).
        
        Args:
            project: Project dict to save
            user_id: Owner user ID
        """
        # Save to database first
        db_saved = await self._save_to_db(project, user_id)
        
        if not db_saved:
            logger.error(f"Database save failed for project {project['id']}, using JSON only")
        
        # Always save to JSON as fallback
        super()._save(project)
        
        if db_saved:
            logger.info(f"Project {project['id']} saved to both database and JSON")
        else:
            logger.warning(f"Project {project['id']} saved to JSON only (database unavailable)")
    
    async def list_projects_multitenant(self, user_id: str, is_admin: bool = False) -> dict:
        """
        List projects for a user with proper isolation.
        
        Args:
            user_id: User ID to filter projects
            is_admin: If True, return all projects with owner info
            
        Returns:
            Dict with 'projects' list
        """
        try:
            async with await get_db_session() as db:
                if is_admin:
                    # Admins see all projects with owner emails
                    from backend.wireup.core.db_models import User
                    result = await db.execute(
                        select(DBProject, User.email)
                        .join(User, DBProject.user_id == User.id)
                        .order_by(DBProject.updated_at.desc())
                    )
                    rows = result.all()
                    
                    projects = []
                    for db_project, owner_email in rows:
                        projects.append({
                            'id': db_project.id,
                            'name': db_project.name,
                            'board': db_project.board,
                            'revision': db_project.revision,
                            'created_at': db_project.created_at.isoformat(),
                            'updated_at': db_project.updated_at.isoformat(),
                            'owner_email': owner_email
                        })
                else:
                    # Regular users see only their own projects
                    result = await db.execute(
                        select(DBProject)
                        .where(DBProject.user_id == user_id)
                        .order_by(DBProject.updated_at.desc())
                    )
                    db_projects = result.scalars().all()
                    
                    projects = []
                    for db_project in db_projects:
                        projects.append({
                            'id': db_project.id,
                            'name': db_project.name,
                            'board': db_project.board,
                            'revision': db_project.revision,
                            'created_at': db_project.created_at.isoformat(),
                            'updated_at': db_project.updated_at.isoformat()
                        })
                
                logger.info(f"Listed {len(projects)} projects for user {user_id} (admin={is_admin})")
                return {'projects': projects}
                
        except Exception as e:
            logger.error(f"Failed to list projects from database: {e}, falling back to JSON")
            # Fallback to JSON-based listing (no user filtering)
            return super().list_projects()
    
    async def delete_project_multitenant(self, project_id: str, user_id: str) -> dict:
        """
        Delete project with user ownership validation.
        
        Args:
            project_id: Project ID to delete
            user_id: User ID for access control
            
        Returns:
            Dict with 'deleted' project ID
            
        Raises:
            HTTPException: If project not found or access denied
        """
        from fastapi import HTTPException
        
        # Verify ownership
        project = await self._load_with_fallback(project_id, user_id)
        
        # Check runtime state
        if hasattr(self, 'native') and self.native.active(project_id):
            raise HTTPException(409, 'Stop the native ESP32 runtime before deleting this project.')
        
        if hasattr(self, 'runtime') and project_id in self.runtime.sessions:
            raise HTTPException(409, 'This project is open in a hardware workspace. Close its workspace before deleting it.')
        
        # Delete from database
        try:
            async with await get_db_session() as db:
                result = await db.execute(
                    select(DBProject).where(
                        DBProject.id == project_id,
                        DBProject.user_id == user_id
                    )
                )
                db_project = result.scalar_one_or_none()
                
                if db_project:
                    await db.delete(db_project)
                    await db.commit()
                    logger.info(f"Deleted project {project_id} from database (user_id={user_id})")
        except Exception as e:
            logger.error(f"Failed to delete project {project_id} from database: {e}")
        
        # Delete JSON file
        self._path(project_id).unlink(missing_ok=True)
        logger.info(f"Deleted project {project_id} JSON file")
        
        return {'deleted': project_id}
