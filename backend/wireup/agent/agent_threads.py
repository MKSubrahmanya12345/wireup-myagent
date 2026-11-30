"""Saved agent conversations.

OpenCode keeps its sessions inside the box container, and a free Render service
has no disk: every redeploy and every wake after the sleep starts empty. The
conversation the user sees must not depend on that, so WireUp stores it in
Postgres and treats the box session as a cache:

    agent_threads   one row per conversation (owner, title, box_session_id)
    agent_messages  append-only turns (role, text, tools, model, error)

The box session id lives on the thread and can be replaced at any time; the
history does not move. When the database is unreachable the bridge still talks to
the box — it just reports ``persisted: false`` instead of pretending to save.
"""

from __future__ import annotations

import json
import secrets
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select

from backend.wireup.core.auth import get_password_hash
from backend.wireup.core.db_models import AgentMessage, AgentThread, User
from backend.wireup.core.database import AsyncSessionLocal
from backend.wireup.core.logging_config import get_logger

logger = get_logger('wireup.agent_threads')

MAX_TITLE = 120


def new_id() -> str:
    return str(uuid.uuid4())


def title_from(text: str) -> str:
    cleaned = ' '.join((text or '').split())
    return cleaned[:MAX_TITLE] or 'New chat'


def serialise_message(message: AgentMessage) -> dict[str, Any]:
    return {
        'id': message.id,
        'role': message.role,
        'text': message.text or '',
        'model': message.model,
        'provider': getattr(message, 'provider', None) or 'opencode',
        'project_id': getattr(message, 'project_id', None),
        'project_name': getattr(message, 'project_name', None),
        'usage': _serialise_usage(message) if message.role == 'assistant' else None,
        'tools': message.tools or [],
        'error': message.error,
        'created': message.created_at.timestamp() if message.created_at else None,
    }


def _serialise_usage(message: AgentMessage) -> dict[str, Any] | None:
    usage = {
        'input_tokens': int(getattr(message, 'input_tokens', 0) or 0),
        'output_tokens': int(getattr(message, 'output_tokens', 0) or 0),
        'reasoning_tokens': int(getattr(message, 'reasoning_tokens', 0) or 0),
        'cache_read_tokens': int(getattr(message, 'cache_read_tokens', 0) or 0),
        'cache_write_tokens': int(getattr(message, 'cache_write_tokens', 0) or 0),
        'cost_usd': float(message.cost_usd) if getattr(message, 'cost_usd', None) is not None else None,
    }
    usage['total_tokens'] = sum(value for key, value in usage.items() if key != 'cost_usd' and isinstance(value, int))
    if usage['total_tokens'] == 0 and usage['cost_usd'] is None:
        return None
    return usage


def serialise_thread(thread: AgentThread, message_count: int | None = None) -> dict[str, Any]:
    payload = {
        'id': thread.id,
        'title': thread.title,
        'created': thread.created_at.timestamp() if thread.created_at else None,
        'updated': thread.updated_at.timestamp() if thread.updated_at else None,
        'recoverable': thread.box_session_id is not None,
        'project_id': getattr(thread, 'project_id', None),
        'project_name': getattr(thread, 'project_name', None),
    }
    if message_count is not None:
        payload['messages'] = message_count
    return payload


_available: tuple[bool, float] | None = None


async def available(ttl: float = 20.0) -> bool:
    """Can conversations be saved right now? Cached: /status polls this."""

    global _available
    if _available is not None and time.time() - _available[1] < ttl:
        return _available[0]
    ok = False
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(select(AgentThread.id).limit(1))
        ok = True
    except Exception as error:
        logger.warning('agent history storage is unavailable: %s', error)
    _available = (ok, time.time())
    return ok


# --- reads -----------------------------------------------------------------
async def list_threads(owner: str, limit: int = 40) -> list[dict[str, Any]] | None:
    """None means "the database is not available", not "no threads"."""

    try:
        async with AsyncSessionLocal() as db:
            rows = (await db.execute(
                select(AgentThread).where(AgentThread.owner == owner)
                .order_by(AgentThread.updated_at.desc()).limit(max(1, min(limit, 100)))
            )).scalars().all()
            out = []
            for thread in rows:
                count = len((await db.execute(
                    select(AgentMessage.id).where(AgentMessage.thread_id == thread.id)
                )).scalars().all())
                out.append(serialise_thread(thread, count))
            return out
    except Exception as error:  # database expired / unreachable
        logger.warning('agent history unavailable (%s); the chat still works unsaved', error)
        return None


async def create_thread(owner: str, title: str | None = None,
                       project_id: str | None = None, project_name: str | None = None) -> dict[str, Any] | None:
    try:
        async with AsyncSessionLocal() as db:
            thread = AgentThread(id=new_id(), owner=owner, title=(title or None))
            if project_id:
                thread.project_id = project_id
            if project_name:
                thread.project_name = project_name
            db.add(thread)
            await db.commit()
            await db.refresh(thread)
            return serialise_thread(thread, 0)
    except Exception as error:
        logger.warning('could not create a saved conversation: %s', error)
        return None


async def bind_hosted_session(session_id: str, email: str, label: str | None = None) -> str | None:
    """Bind a LangGraph agent conversation to a real backend user.

    The local agent signs users in through the hosted service, but workspace
    tools need a backend `user:<uuid>` owner. Resolve (or provision) that user
    by email here, then save the conversation under it so MCP tool calls can
    recover the tenant from `sessionID` metadata.
    """
    normalized = (email or '').strip().lower()
    if not session_id or not normalized:
        return None
    try:
        async with AsyncSessionLocal() as db:
            user = (await db.execute(
                select(User).where(User.email == normalized)
            )).scalars().first()
            if user is None:
                user = User(
                    email=normalized,
                    password_hash=get_password_hash(secrets.token_urlsafe(32)),
                    full_name=(label or normalized)[:255],
                    role='user',
                    is_active=True,
                )
                db.add(user)
                await db.flush()
            if user.is_active is not True:
                return None
            owner = f'user:{user.id}'
            thread = (await db.execute(
                select(AgentThread).where(AgentThread.box_session_id == session_id)
            )).scalars().first()
            if thread is None:
                db.add(AgentThread(
                    id=new_id(),
                    owner=owner,
                    title=(label or 'Agent session')[:200],
                    box_session_id=session_id,
                ))
            elif thread.owner != owner:
                logger.warning('refusing to rebind agent session %s to another owner', session_id)
                return None
            await db.commit()
            return owner
    except Exception as error:
        logger.warning('could not bind agent session %s: %s', session_id, error)
        return None


async def load_thread(thread_id: str, owner: str) -> AgentThread | None:
    try:
        async with AsyncSessionLocal() as db:
            return (await db.execute(
                select(AgentThread).where(AgentThread.id == thread_id, AgentThread.owner == owner)
            )).scalars().first()
    except Exception as error:
        logger.warning('could not read conversation %s: %s', thread_id, error)
        return None


async def owner_id_for_agent_session(session_id: str | None) -> str | None:
    """Resolve tenant identity from the database-owned agent conversation.

    The remote MCP transport uses a service credential, so tool calls recover
    the initiating user from the OpenCode session (or Bedrock thread) rather
    than treating that shared service credential as a user identity.
    """
    if not session_id:
        return None
    try:
        import uuid
        async with AsyncSessionLocal() as db:
            if session_id.startswith('bedrock:'):
                thread_id = session_id.removeprefix('bedrock:')
                result = await db.execute(select(AgentThread.owner).where(AgentThread.id == thread_id))
            else:
                result = await db.execute(select(AgentThread.owner).where(AgentThread.box_session_id == session_id))
            owner = result.scalar_one_or_none()
            # Some MCP clients surface the WireUp thread context rather than
            # the OpenCode box-session id. Both are persisted server-side, so
            # accept either exact identifier; never infer the latest account.
            if owner is None and not session_id.startswith('bedrock:'):
                result = await db.execute(select(AgentThread.owner).where(AgentThread.id == session_id))
                owner = result.scalar_one_or_none()
        if not isinstance(owner, str) or not owner.startswith('user:'):
            return None
        user_id = uuid.UUID(owner.removeprefix('user:'))
        from backend.wireup.core.db_models import User
        async with AsyncSessionLocal() as db:
            active = await db.execute(select(User.is_active).where(User.id == user_id))
            if active.scalar_one_or_none() is not True:
                return None
        return str(user_id)
    except Exception as error:
        logger.warning('could not resolve tenant for agent session %s: %s', session_id, error)
        return None


async def history(thread_id: str, owner: str) -> list[dict[str, Any]] | None:
    try:
        async with AsyncSessionLocal() as db:
            if not (await db.execute(
                select(AgentThread.id).where(AgentThread.id == thread_id, AgentThread.owner == owner)
            )).scalars().first():
                return []
            rows = (await db.execute(
                select(AgentMessage).where(AgentMessage.thread_id == thread_id)
                .order_by(AgentMessage.created_at.asc(), AgentMessage.id.asc())
            )).scalars().all()
            return [serialise_message(row) for row in rows]
    except Exception as error:
        logger.warning('could not read the history of %s: %s', thread_id, error)
        return None


# --- writes ----------------------------------------------------------------
async def delete_thread(thread_id: str, owner: str) -> bool:
    try:
        async with AsyncSessionLocal() as db:
            thread = (await db.execute(
                select(AgentThread).where(AgentThread.id == thread_id, AgentThread.owner == owner)
            )).scalars().first()
            if thread is None:
                return False
            await db.delete(thread)
            await db.commit()
            # The MCP transport caches session -> owner briefly, so a deleted
            # conversation must not keep resolving to its former owner.
            from backend.wireup.agent.mcp_http import invalidate_owner_cache
            invalidate_owner_cache(thread_id)
            return True
    except Exception as error:
        logger.warning('could not delete conversation %s: %s', thread_id, error)
        return False


async def set_box_session(thread_id: str, box_session_id: str | None) -> None:
    try:
        async with AsyncSessionLocal() as db:
            thread = (await db.execute(select(AgentThread).where(AgentThread.id == thread_id))).scalars().first()
            if thread is None:
                return
            thread.box_session_id = box_session_id
            await db.commit()
    except Exception as error:
        logger.warning('could not point conversation %s at a box session: %s', thread_id, error)


async def append_message(thread_id: str, *, role: str, text: str = '', model: str | None = None,
                         tools: list[dict[str, Any]] | None = None, error: str | None = None,
                         title: str | None = None, provider: str | None = None,
                         project_id: str | None = None, project_name: str | None = None,
                         usage: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Append one turn. Returns the stored row, or None when nothing is saved."""

    if not text and not tools and not error:
        return None
    try:
        async with AsyncSessionLocal() as db:
            thread = (await db.execute(select(AgentThread).where(AgentThread.id == thread_id))).scalars().first()
            if thread is None:
                return None
            message = AgentMessage(id=new_id(), thread_id=thread_id, role=role, text=text[:200000],
                                   model=(model or None), tools=tools or [], error=error,
                                   project_id=project_id, project_name=project_name,
                                   provider=provider or 'opencode')
            if usage and role == 'assistant':
                message.input_tokens = int(usage.get('input_tokens') or 0)
                message.output_tokens = int(usage.get('output_tokens') or 0)
                message.reasoning_tokens = int(usage.get('reasoning_tokens') or 0)
                message.cache_read_tokens = int(usage.get('cache_read_tokens') or 0)
                message.cache_write_tokens = int(usage.get('cache_write_tokens') or 0)
                cost = usage.get('cost_usd')
                message.cost_usd = float(cost) if isinstance(cost, (int, float)) else None
            db.add(message)
            if title and not thread.title:
                thread.title = title
            if project_id and project_id != getattr(thread, 'project_id', None):
                thread.project_id = project_id
                thread.project_name = project_name
            elif project_name and project_id and not getattr(thread, 'project_name', None):
                thread.project_name = project_name
            thread.updated_at = datetime.now(timezone.utc)
            await db.commit()
            await db.refresh(message)
            return serialise_message(message)
    except Exception as problem:
        logger.warning('could not save a %s turn in %s: %s', role, thread_id, problem)
        return None


async def require_thread(thread_id: str, owner: str) -> dict[str, Any]:
    record = await load_thread(thread_id, owner)
    if record is None:
        raise HTTPException(404, 'That conversation is not saved on this account.')
    return {'id': record.id, 'owner': record.owner, 'box_session_id': record.box_session_id,
            'title': record.title, 'project_id': getattr(record, 'project_id', None),
            'project_name': getattr(record, 'project_name', None)}


def summarise_tools(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep tool calls small and serialisable for the stored transcript.

    Input/output are truncated so transcripts stay small, but the operator
    can still see what each tool received and returned.
    """

    def _truncate(value: Any, limit: int = 2000) -> str:
        text = json.dumps(value, default=str) if not isinstance(value, str) else value
        if len(text) > limit:
            return text[:limit] + f'… ({len(text) - limit} more chars)'
        return text

    tools = []
    for part in parts or []:
        if not isinstance(part, dict) or part.get('type') != 'tool':
            continue
        state = part.get('state') or {}
        entry = {'id': part.get('id') or new_id(), 'name': part.get('tool') or 'tool',
                 'status': state.get('status') or 'unknown', 'title': state.get('title')}
        error = state.get('error')
        if isinstance(error, str) and error.strip():
            entry['error'] = error.strip()[:400]
        tool_input = state.get('input')
        if tool_input is not None:
            entry['input'] = _truncate(tool_input)
        tool_output = state.get('output')
        if tool_output is not None:
            entry['output'] = _truncate(tool_output)
        tools.append(entry)
    try:
        json.dumps(tools)
    except (TypeError, ValueError):
        return []
    return tools
