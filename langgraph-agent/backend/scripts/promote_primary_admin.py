"""Promote the existing designated account without changing its password.

Run from the repository root in Render Shell:
    python -m backend.scripts.promote_primary_admin
"""

import asyncio
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import func, select, update

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

from backend.wireup.core.auth import PRIMARY_ADMIN_EMAIL
from backend.wireup.core.database import AsyncSessionLocal
from backend.wireup.core.db_models import User


async def promote_primary_admin() -> int:
    """Promote and activate the single configured platform admin account."""
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(User).where(func.lower(User.email) == PRIMARY_ADMIN_EMAIL)
        )
        matches = result.scalars().all()

        if len(matches) != 1:
            print(
                f"Error: expected exactly one account for {PRIMARY_ADMIN_EMAIL}; "
                f"found {len(matches)}. No changes made."
            )
            return 1

        account = matches[0]
        changed = account.role != "admin" or not account.is_active
        account.role = "admin"
        account.is_active = True
        demoted = await db.execute(
            update(User)
            .where(
                User.role == "admin",
                func.lower(User.email) != PRIMARY_ADMIN_EMAIL,
            )
            .values(role="user")
        )
        demoted_count = demoted.rowcount or 0
        if changed or demoted_count:
            await db.commit()
            print(f"Promoted and activated {PRIMARY_ADMIN_EMAIL}.")
            if demoted_count:
                print(f"Removed admin role from {demoted_count} other account(s).")
        else:
            print(f"{PRIMARY_ADMIN_EMAIL} is already an active administrator; no changes made.")

        print("The account password was not changed.")
        return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(promote_primary_admin()))
