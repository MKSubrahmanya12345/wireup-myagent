"""Admin-only account dossier helpers: product data grouped by a single tenant."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.wireup.core.db_models import AgentMessage, AgentThread, BetaEvent, BetaFeedback, ChatMessage, Project, User


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _message_error(message: AgentMessage) -> list[dict]:
    output = []
    if message.error:
        output.append({
            "source": "assistant_turn", "context": message.model or "AI response",
            "message": str(message.error)[:2000], "created_at": iso(message.created_at),
            "thread_id": message.thread_id, "message_id": message.id,
        })
    for tool in message.tools or []:
        if isinstance(tool, dict) and (tool.get("status") == "error" or tool.get("error")):
            output.append({
                "source": "tool", "context": str(tool.get("name") or "tool")[:120],
                "message": str(tool.get("error") or tool.get("title") or "Tool reported an error")[:2000],
                "created_at": iso(message.created_at), "thread_id": message.thread_id,
                "message_id": message.id,
            })
    return output


async def account_record(db: AsyncSession, user_id: UUID) -> dict:
    """Return bounded, grouped account history without leaking other tenants."""
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")

    project_rows = (await db.execute(
        select(Project.id, Project.name, Project.board, Project.revision, Project.created_at, Project.updated_at)
        .where(Project.user_id == user_id).order_by(Project.updated_at.desc()).limit(500)
    )).all()
    project_count = (await db.execute(
        select(func.count(Project.id)).where(Project.user_id == user_id)
    )).scalar() or 0
    owner = f"user:{user_id}"
    thread_count_total = (await db.execute(
        select(func.count(AgentThread.id)).where(AgentThread.owner == owner)
    )).scalar() or 0
    agent_message_count_total = (await db.execute(
        select(func.count(AgentMessage.id)).join(AgentThread, AgentThread.id == AgentMessage.thread_id)
        .where(AgentThread.owner == owner)
    )).scalar() or 0
    threads = (await db.execute(
        select(AgentThread).where(AgentThread.owner == owner).order_by(AgentThread.updated_at.desc()).limit(500)
    )).scalars().all()
    thread_ids = [thread.id for thread in threads]

    thread_counts: dict[str, int] = {}
    agent_messages: list[AgentMessage] = []
    if thread_ids:
        count_rows = await db.execute(
            select(AgentMessage.thread_id, func.count(AgentMessage.id))
            .where(AgentMessage.thread_id.in_(thread_ids)).group_by(AgentMessage.thread_id)
        )
        thread_counts = {thread_id: int(count) for thread_id, count in count_rows.all()}
        agent_messages = list((await db.execute(
            select(AgentMessage).where(AgentMessage.thread_id.in_(thread_ids))
            .order_by(AgentMessage.created_at.desc()).limit(10000)
        )).scalars().all())

    chat_query = await db.execute(
        select(ChatMessage).where(ChatMessage.user_id == user_id)
        .order_by(ChatMessage.created_at.desc()).limit(200)
    )
    chat_messages = chat_query.scalars().all()
    chat_message_count = (await db.execute(
        select(func.count(ChatMessage.id)).where(ChatMessage.user_id == user_id)
    )).scalar() or 0

    event_count_rows = await db.execute(
        select(BetaEvent.event_name, func.count(BetaEvent.id))
        .where(BetaEvent.user_id == user_id).group_by(BetaEvent.event_name)
    )
    event_counts = Counter({name: int(count) for name, count in event_count_rows.all()})
    event_rows = (await db.execute(
        select(BetaEvent).where(BetaEvent.user_id == user_id)
        .order_by(BetaEvent.created_at.desc()).limit(200)
    )).scalars().all()
    feedback_rows = (await db.execute(
        select(BetaFeedback).where(BetaFeedback.user_id == user_id)
        .order_by(BetaFeedback.created_at.desc()).limit(100)
    )).scalars().all()
    feedback_count = (await db.execute(
        select(func.count(BetaFeedback.id)).where(BetaFeedback.user_id == user_id)
    )).scalar() or 0

    usage_row = (await db.execute(
        select(
            func.count(AgentMessage.id),
            func.coalesce(func.sum(AgentMessage.input_tokens), 0),
            func.coalesce(func.sum(AgentMessage.output_tokens), 0),
            func.coalesce(func.sum(AgentMessage.reasoning_tokens), 0),
            func.coalesce(func.sum(AgentMessage.cost_usd), 0.0),
        ).join(AgentThread, AgentThread.id == AgentMessage.thread_id)
        .where(AgentThread.owner == owner, AgentMessage.role == "assistant")
    )).one()
    unpriced_turns = (await db.execute(
        select(func.count(AgentMessage.id)).join(AgentThread, AgentThread.id == AgentMessage.thread_id)
        .where(AgentThread.owner == owner, AgentMessage.role == "assistant", AgentMessage.cost_usd.is_(None))
    )).scalar() or 0
    tools = Counter()
    errors: list[dict] = []
    for message in agent_messages:
        errors.extend(_message_error(message))
        for tool in message.tools or []:
            if isinstance(tool, dict):
                tools[str(tool.get("name") or "unknown")[:120]] += 1

    error_events = [event for event in event_rows if event.event_name in {
        "client_error", "api_failure", "api_throttle", "slow_request",
    }]
    for event in error_events:
        properties = event.properties or {}
        errors.append({
            "source": event.event_name, "context": event.route,
            "message": str(properties.get("error_type") or properties.get("status_code") or "Reliability event"),
            "created_at": iso(event.created_at), "thread_id": None, "message_id": None,
            "details": properties,
        })
    errors.sort(key=lambda item: item.get("created_at") or "", reverse=True)

    usage = {
        "assistant_turns": int(usage_row[0] or 0),
        "input_tokens": int(usage_row[1] or 0),
        "output_tokens": int(usage_row[2] or 0),
        "reasoning_tokens": int(usage_row[3] or 0),
        "cost_usd": round(float(usage_row[4] or 0), 8),
        "unpriced_turns": int(unpriced_turns),
    }

    return {
        "account": {
            "id": str(user.id), "email": user.email, "full_name": user.full_name,
            "role": user.role, "is_active": user.is_active,
            "created_at": iso(user.created_at), "updated_at": iso(user.updated_at),
        },
        "overview": {
            "projects": int(project_count), "agent_threads": int(thread_count_total),
            "agent_messages": int(agent_message_count_total), "project_chat_messages": int(chat_message_count),
            "feedback_items": int(feedback_count), "captured_events": sum(event_counts.values()),
            "recorded_errors": len(errors), "tool_calls": sum(tools.values()),
        },
        "usage": usage,
        "record_limits": {
            "projects_truncated": int(project_count) > len(project_rows),
            "agent_threads_truncated": int(thread_count_total) > len(threads),
            "agent_messages_truncated": int(agent_message_count_total) > len(agent_messages),
            "project_chat_messages_truncated": int(chat_message_count) > len(chat_messages),
            "events_truncated": sum(event_counts.values()) > len(event_rows),
            "feedback_truncated": int(feedback_count) > len(feedback_rows),
        },
        "projects": [{
            "id": project.id, "name": project.name, "board": project.board,
            "revision": project.revision, "created_at": iso(project.created_at),
            "updated_at": iso(project.updated_at),
        } for project in project_rows],
        "agent_threads": [{
            "id": thread.id, "title": thread.title or "Untitled conversation",
            "project_id": thread.project_id, "project_name": thread.project_name,
            "message_count": thread_counts.get(thread.id, 0),
            "created_at": iso(thread.created_at), "updated_at": iso(thread.updated_at),
        } for thread in threads],
        "project_chat_messages": [{
            "id": str(message.id), "project_id": message.project_id,
            "role": message.role, "content": message.content,
            "created_at": iso(message.created_at),
        } for message in chat_messages],
        "tool_usage": [{"name": name, "calls": count} for name, count in tools.most_common(100)],
        "errors": errors[:200],
        "event_counts": dict(event_counts),
        "recent_events": [{
            "id": str(event.id), "event_name": event.event_name, "route": event.route,
            "properties": event.properties or {}, "created_at": iso(event.created_at),
        } for event in event_rows],
        "feedback": [{
            "id": str(item.id), "category": item.category, "rating": item.rating,
            "message": item.message, "route": item.route, "status": item.status,
            "created_at": iso(item.created_at),
        } for item in feedback_rows],
    }


async def thread_record(db: AsyncSession, user_id: UUID, thread_id: str) -> dict:
    """Read one conversation only after verifying its tenant owner."""
    owner = f"user:{user_id}"
    thread = (await db.execute(
        select(AgentThread).where(AgentThread.id == thread_id, AgentThread.owner == owner)
    )).scalar_one_or_none()
    if thread is None:
        raise HTTPException(status_code=404, detail="Conversation not found for this account")
    messages = (await db.execute(
        select(AgentMessage).where(AgentMessage.thread_id == thread.id)
        .order_by(AgentMessage.created_at.asc(), AgentMessage.id.asc()).limit(5000)
    )).scalars().all()
    return {
        "thread": {
            "id": thread.id, "title": thread.title, "project_id": thread.project_id,
            "project_name": thread.project_name, "created_at": iso(thread.created_at),
            "updated_at": iso(thread.updated_at),
        },
        "messages": [{
            "id": message.id, "role": message.role, "text": message.text,
            "model": message.model, "provider": message.provider,
            "project_id": message.project_id, "project_name": message.project_name,
            "tools": message.tools or [], "error": message.error,
            "input_tokens": int(message.input_tokens or 0),
            "output_tokens": int(message.output_tokens or 0),
            "cost_usd": float(message.cost_usd) if message.cost_usd is not None else None,
            "created_at": iso(message.created_at),
        } for message in messages],
    }
