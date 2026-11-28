"""
One-time migration script to move JSON projects to PostgreSQL database.

Usage:
    python -m backend.scripts.migrate_projects
"""

import asyncio
import json
import sys
from pathlib import Path
from datetime import datetime, timezone
import uuid

# Add parent directory to path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import select
from backend.wireup.core.database import AsyncSessionLocal
from backend.wireup.core.db_models import User, Project as DBProject


async def migrate_projects():
    """Migrate all JSON projects to database under admin user."""
    
    print("=" * 60)
    print("WireUp Project Migration: JSON → PostgreSQL")
    print("=" * 60)
    print()
    
    # Get database session
    async with AsyncSessionLocal() as db:
        # Find admin user
        result = await db.execute(
            select(User).where(User.email == 'admin@wireup.space')
        )
        admin_user = result.scalar_one_or_none()
        
        if not admin_user:
            print("❌ Error: Admin user (admin@wireup.space) not found in database")
            print("   Please create an admin user first")
            return 1
        
        print(f"✓ Found admin user: {admin_user.email} (ID: {admin_user.id})")
        print()
        
        # Find JSON project files
        data_dir = Path(__file__).resolve().parents[2] / 'backend' / 'data' / 'hardware'
        
        if not data_dir.exists():
            print(f"❌ Error: Data directory not found: {data_dir}")
            return 1
        
        json_files = list(data_dir.glob('*.json'))
        
        if not json_files:
            print(f"⚠️  No JSON project files found in {data_dir}")
            return 0
        
        print(f"Found {len(json_files)} JSON project files to migrate")
        print()
        
        # Migrate each project
        migrated = 0
        skipped = 0
        failed = 0
        
        for json_file in json_files:
            project_id = json_file.stem
            
            try:
                # Load JSON project
                with open(json_file, 'r', encoding='utf-8') as f:
                    project_data = json.load(f)
                
                # Check if already in database
                result = await db.execute(
                    select(DBProject).where(DBProject.id == project_id)
                )
                existing = result.scalar_one_or_none()
                
                if existing:
                    print(f"⊘ Skipping {project_id} - already in database")
                    skipped += 1
                    continue
                
                # Extract database fields
                project_name = project_data.get('name', 'Untitled circuit')
                board = project_data.get('board', 'unselected')
                revision = project_data.get('revision', 1)
                runtime_token = project_data.get('runtime_token')
                
                # Parse timestamps
                created_at_str = project_data.get('created_at')
                updated_at_str = project_data.get('updated_at')
                
                try:
                    created_at = datetime.fromisoformat(created_at_str.replace('Z', '+00:00')) if created_at_str else datetime.now(timezone.utc)
                except:
                    created_at = datetime.now(timezone.utc)
                
                try:
                    updated_at = datetime.fromisoformat(updated_at_str.replace('Z', '+00:00')) if updated_at_str else datetime.now(timezone.utc)
                except:
                    updated_at = datetime.now(timezone.utc)
                
                # Build JSONB data field
                data = {
                    'components': project_data.get('components', []),
                    'wires': project_data.get('wires', []),
                    'firmware': project_data.get('firmware', {}),
                    'history': project_data.get('history', []),
                    '_undo': project_data.get('_undo', []),
                    'compiler': project_data.get('compiler'),
                    '_artifacts': project_data.get('_artifacts', {}),
                }
                
                # Create database record
                db_project = DBProject(
                    id=project_id,
                    user_id=admin_user.id,
                    name=project_name,
                    board=board,
                    revision=revision,
                    data=data,
                    runtime_token=runtime_token,
                    created_at=created_at,
                    updated_at=updated_at
                )
                
                db.add(db_project)
                await db.commit()
                
                print(f"✓ Migrated {project_id}: \"{project_name}\" (board: {board})")
                migrated += 1
                
            except Exception as e:
                print(f"✗ Failed to migrate {project_id}: {e}")
                failed += 1
                await db.rollback()
        
        print()
        print("=" * 60)
        print("Migration Summary:")
        print(f"  ✓ Migrated: {migrated}")
        print(f"  ⊘ Skipped:  {skipped}")
        print(f"  ✗ Failed:   {failed}")
        print("=" * 60)
        print()
        
        if migrated > 0:
            print("✓ JSON files are preserved as fallback storage")
            print(f"✓ All {migrated} projects are now owned by {admin_user.email}")
        
        return 0 if failed == 0 else 1


if __name__ == '__main__':
    exit_code = asyncio.run(migrate_projects())
    sys.exit(exit_code)
