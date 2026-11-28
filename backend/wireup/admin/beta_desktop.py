"""Desktop beta report ingestion.

The Electron app (``electron/beta.cjs``) produces a report the tester has
explicitly reviewed: OS/CPU/memory, toolchain state, profile answers and their
per-task notes. It contains no prompts, code, API keys or project contents.

This endpoint stores that report for the team to triage. It is separate from
``beta_telemetry`` on purpose:

* web telemetry is automatic, route-level and privacy-minimized;
* a desktop report is manual, human-written and opt-in.

Because the reviewer of a report needs free-text ("what broke, in your words"),
the payload is stored as-is after validation. Submissions are size-capped and
require either an authenticated tester or a shared beta token, so the endpoint
cannot be used as an anonymous file drop.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Column, DateTime, Integer, String, Text, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.wireup.core.database import Base, get_db
from backend.wireup.core.db_models import utc_now

router = APIRouter(prefix="/api/beta", tags=["beta desktop reports"])

MAX_REPORT_BYTES = 256 * 1024


class DesktopReport(Base):
    """One reviewed desktop beta report."""

    __tablename__ = "beta_desktop_reports"

    id = Column(Integer, primary_key=True, autoincrement=True)
    received_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    app_version = Column(String(40), nullable=True)
    platform = Column(String(40), nullable=True)
    tester_email = Column(String(255), nullable=True)
    payload = Column(Text, nullable=False)


class DesktopReportInput(BaseModel):
    """Shape produced by electron/beta.cjs buildReport()."""

    model_config = ConfigDict(extra="allow")  # forward-compatible: new task fields

    app: str | None = Field(default=None, max_length=80)
    generatedAt: str | None = Field(default=None, max_length=40)
    system: dict = Field(default_factory=dict)
    toolchain: dict | None = None
    profile: dict = Field(default_factory=dict)
    progress: dict | None = None
    tasks: list[dict] = Field(default_factory=list)
    privacy: str | None = Field(default=None, max_length=400)


def _beta_token() -> str | None:
    value = (os.getenv("WIREUP_BETA_SUBMIT_TOKEN") or "").strip()
    return value or None


def _tester_from_auth(request: Request) -> str | None:
    """Best-effort: the security middleware records an authenticated user id."""
    security = request.scope.get("wireup.security") or {}
    user_id = security.get("user_id")
    return str(user_id) if user_id else None


@router.post("/desktop-report", status_code=status.HTTP_201_CREATED)
async def submit_desktop_report(
    payload: DesktopReportInput,
    request: Request,
    db: AsyncSession = Depends(get_db),
    x_beta_token: str | None = Header(default=None, alias="X-Beta-Token"),
):
    """Store a reviewed desktop beta report.

    Auth: an authenticated tester, or the shared ``WIREUP_BETA_SUBMIT_TOKEN``
    (so a tester without a web account can still send one). With neither
    configured the endpoint refuses, rather than accepting anonymous uploads.
    """
    expected = _beta_token()
    tester = _tester_from_auth(request)
    if tester is None:
        if expected is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Desktop report submission is closed. Export the report and send it to the team.",
            )
        if not x_beta_token or x_beta_token != expected:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid beta token.")

    body = json.dumps(payload.model_dump(), separators=(",", ":"))
    if len(body.encode("utf-8")) > MAX_REPORT_BYTES:
        raise HTTPException(status_code=413, detail="Report too large (limit 256 KB).")

    system = payload.system or {}
    profile = payload.profile or {}
    row = DesktopReport(
        app_version=str(profile.get("app_version") or system.get("electron") or "")[:40] or None,
        platform=str(system.get("platform") or "")[:40] or None,
        tester_email=str(profile.get("email") or "")[:255] or None,
        payload=body,
    )
    db.add(row)
    await db.commit()
    return {"ok": True, "id": row.id, "received_at": datetime.now(timezone.utc).isoformat()}


@router.get("/desktop-report/summary")
async def desktop_report_summary(
    db: AsyncSession = Depends(get_db),
    x_beta_token: str | None = Header(default=None, alias="X-Beta-Token"),
    authorization: str | None = Header(default=None),
):
    """How many reports have landed. Staff only; never returns report contents."""
    if not authorization and (not _beta_token() or x_beta_token != _beta_token()):
        raise HTTPException(status_code=401, detail="Authentication required.")
    ids = (await db.execute(select(DesktopReport.id))).scalars().all()
    return {"reports": len(ids), "latest_id": max(ids) if ids else None}
