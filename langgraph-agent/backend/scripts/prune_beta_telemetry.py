"""Delete beta telemetry and feedback older than the configured retention window.

Set BETA_TELEMETRY_RETENTION_DAYS (default 180) and run daily from a scheduled
job that has the backend's DATABASE_URL:
    python -m backend.scripts.prune_beta_telemetry
"""

import asyncio
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import delete

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

from backend.wireup.core.database import AsyncSessionLocal
from backend.wireup.core.db_models import BetaEvent, BetaFeedback


def retention_days() -> int:
    try:
        value = int(os.getenv("BETA_TELEMETRY_RETENTION_DAYS", "180"))
    except ValueError:
        value = 180
    return max(30, min(value, 730))


async def prune() -> tuple[int, int]:
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=retention_days())
    async with AsyncSessionLocal() as db:
        events = await db.execute(delete(BetaEvent).where(BetaEvent.created_at < cutoff))
        feedback = await db.execute(delete(BetaFeedback).where(BetaFeedback.created_at < cutoff))
        await db.commit()
        return events.rowcount or 0, feedback.rowcount or 0


if __name__ == "__main__":
    deleted_events, deleted_feedback = asyncio.run(prune())
    print(f"Removed {deleted_events} beta events and {deleted_feedback} feedback items older than {retention_days()} days.")
