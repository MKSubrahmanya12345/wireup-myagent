"""Script to create an admin user."""

import asyncio
import sys
from getpass import getpass
from pathlib import Path
from sqlalchemy import select
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[2] / '.env')

from backend.wireup.core.database import AsyncSessionLocal
from backend.wireup.core.db_models import User
from backend.wireup.core.auth import PRIMARY_ADMIN_EMAIL, get_password_hash, validate_password, validate_email


async def create_admin():
    """Interactive script to create an admin user."""
    print("\n=== Create Admin User ===\n")
    
    # Get user input
    email = input("Admin email: ").strip()
    try:
        validate_email(email)
    except ValueError as e:
        print(f"Error: {e}")
        return 1
    if email.casefold() != PRIMARY_ADMIN_EMAIL:
        print(f"Error: only {PRIMARY_ADMIN_EMAIL} can be created as an administrator")
        return 1
    
    password = getpass("Admin password: ")
    password_confirm = getpass("Confirm password: ")
    
    if password != password_confirm:
        print("Error: Passwords do not match")
        return 1
    
    try:
        validate_password(password)
    except ValueError as e:
        print(f"Error: {e}")
        return 1
    
    full_name = input("Full name (optional): ").strip() or None
    
    # Create admin user
    async with AsyncSessionLocal() as db:
        # Check if user already exists
        result = await db.execute(select(User).where(User.email == email))
        existing = result.scalar_one_or_none()
        
        if existing:
            print(f"\nError: User with email {email} already exists")
            return 1
        
        # Create new admin user
        admin = User(
            email=email,
            password_hash=get_password_hash(password),
            full_name=full_name,
            role="admin",
            is_active=True,
        )
        
        db.add(admin)
        await db.commit()
        await db.refresh(admin)
        
        print(f"\n✓ Admin user created successfully!")
        print(f"  ID: {admin.id}")
        print(f"  Email: {admin.email}")
        print(f"  Name: {admin.full_name or '(not set)'}")
        print(f"  Created: {admin.created_at}")
        print("\nYou can now login with these credentials.\n")
    
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(create_admin()))
