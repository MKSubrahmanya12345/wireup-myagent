"""Aggregation of the per-prompt usage ledger for the admin panel.

Reads only; every row of `agent_messages` with role 'assistant' is one billed
turn ("prompt"). Groupings are computed in Python over the recent window so
the same code runs on SQLite and Postgres without date-truncation Dialects.
Cost figures are estimates (see usage_pricing).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.wireup.core.db_models import AgentMessage, AgentThread, Project, User

_TOKEN_FIELDS = ('input_tokens', 'output_tokens', 'reasoning_tokens', 'cache_read_tokens', 'cache_write_tokens')


def _bucket() -> dict[str, Any]:
    return {
        'prompts': 0, 'input_tokens': 0, 'output_tokens': 0, 'reasoning_tokens': 0,
        'cache_read_tokens': 0, 'cache_write_tokens': 0, 'total_tokens': 0, 'cost_usd': 0.0,
    }


def _add(bucket: dict[str, Any], message: AgentMessage) -> None:
    bucket['prompts'] += 1
    for field in _TOKEN_FIELDS:
        bucket[field] += int(getattr(message, field) or 0)
    bucket['total_tokens'] += sum(int(getattr(message, field) or 0) for field in _TOKEN_FIELDS)
    bucket['cost_usd'] += float(message.cost_usd or 0.0)


def _finish(bucket: dict[str, Any], **extra: Any) -> dict[str, Any]:
    bucket['cost_usd'] = round(bucket['cost_usd'], 6)
    bucket['avg_cost_usd'] = round(bucket['cost_usd'] / bucket['prompts'], 6) if bucket['prompts'] else 0.0
    return {**extra, **bucket}


async def usage_summary(db: AsyncSession, *, days: int = 30, recent: int = 25) -> dict[str, Any]:
    days = min(max(days, 1), 365)
    recent = min(max(recent, 1), 100)
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)

    rows = list(await db.scalars(
        select(AgentMessage)
        .where(AgentMessage.role == 'assistant', AgentMessage.created_at >= since)
        .order_by(AgentMessage.created_at.asc())
    ))

    thread_ids = {message.thread_id for message in rows}
    threads: dict[str, AgentThread] = {}
    if thread_ids:
        for thread in await db.scalars(select(AgentThread).where(AgentThread.id.in_(thread_ids))):
            threads[thread.id] = thread

    owners = {thread.owner for thread in threads.values()}
    user_labels: dict[str, str] = {}
    if owners:
        # Browser conversations use owner='user:<uuid>'; older rows may store
        # the bare UUID. Strip the namespace before binding against users.id,
        # which is a PostgreSQL UUID column. Passing 'user:<uuid>' through as a
        # fallback string makes this query fail on production PostgreSQL.
        import uuid as _uuid
        owner_ids: list[Any] = []
        for owner in owners:
            raw_id = owner.removeprefix('user:')
            try:
                owner_ids.append(_uuid.UUID(raw_id))
            except (ValueError, TypeError):
                continue
        if owner_ids:
            for user in await db.scalars(select(User).where(User.id.in_(owner_ids))):
                label = user.full_name or user.email or str(user.id)
                user_labels[str(user.id)] = label
                user_labels[f'user:{user.id}'] = label

    project_names: dict[str, str] = {}
    project_ids = {message.project_id for message in rows if message.project_id}
    if project_ids:
        for project_id, name in await db.execute(
            select(Project.id, Project.name).where(Project.id.in_(project_ids))
        ):
            project_names[project_id] = name

    totals = _bucket()
    today = _bucket()
    today_key = datetime.now(timezone.utc).date().isoformat()
    daily: dict[str, dict[str, Any]] = defaultdict(_bucket)
    per_project: dict[str, dict[str, Any]] = defaultdict(_bucket)
    per_thread: dict[str, dict[str, Any]] = defaultdict(_bucket)
    per_user: dict[str, dict[str, Any]] = defaultdict(_bucket)
    per_model: dict[str, dict[str, Any]] = defaultdict(_bucket)
    per_provider: dict[str, dict[str, Any]] = defaultdict(_bucket)

    for message in rows:
        _add(totals, message)
        day = message.created_at.date().isoformat() if message.created_at else today_key
        _add(daily[day], message)
        if day == today_key:
            _add(today, message)
        _add(per_project[message.project_id or '__none__'], message)
        thread_bucket = per_thread[message.thread_id]
        _add(thread_bucket, message)
        thread_bucket['last_at'] = message.created_at
        owner = threads[message.thread_id].owner if message.thread_id in threads else 'unknown'
        _add(per_user[owner], message)
        _add(per_model[message.model or 'unknown'], message)
        _add(per_provider[message.provider or 'opencode'], message)

    def thread_item(thread_id: str, bucket: dict[str, Any]) -> dict[str, Any]:
        thread = threads.get(thread_id)
        owner = thread.owner if thread else 'unknown'
        last_at = bucket.pop('last_at', None)
        return _finish(bucket,
            thread_id=thread_id,
            title=(thread.title if thread else '') or 'Chat',
            project_id=thread.project_id if thread else None,
            project_name=thread.project_name if thread else None,
            user_id=owner,
            user_name=user_labels.get(owner, owner),
            last_at=last_at.isoformat() + 'Z' if last_at else None,
        )

    recent_prompts = []
    for message in rows[-recent:][::-1]:
        thread = threads.get(message.thread_id)
        owner = thread.owner if thread else 'unknown'
        recent_prompts.append({
            'id': message.id,
            'created_at': message.created_at.isoformat() + 'Z' if message.created_at else None,
            'thread_id': message.thread_id,
            'thread_title': (thread.title if thread else '') or 'Chat',
            'user_id': owner,
            'user_name': user_labels.get(owner, owner),
            'project_id': message.project_id,
            'project_name': message.project_name or project_names.get(message.project_id or ''),
            'provider': message.provider or 'opencode',
            'model': message.model,
            'input_tokens': message.input_tokens or 0,
            'output_tokens': message.output_tokens or 0,
            'reasoning_tokens': message.reasoning_tokens or 0,
            'cache_read_tokens': message.cache_read_tokens or 0,
            'cache_write_tokens': message.cache_write_tokens or 0,
            'total_tokens': sum(int(getattr(message, field) or 0) for field in _TOKEN_FIELDS),
            'cost_usd': float(message.cost_usd) if message.cost_usd is not None else None,
        })

    by_cost = lambda items: sorted(items, key=lambda item: (-item['cost_usd'], -item['total_tokens']))  # noqa: E731

    return {
        'days': days,
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'totals': _finish(totals),
        'today': _finish(today, date=today_key),
        'daily': [_finish(bucket, date=day) for day, bucket in sorted(daily.items())],
        'per_project': by_cost([
            _finish(bucket, project_id=(None if key == '__none__' else key),
                    project_name=(project_names.get(key) if key != '__none__' else None) or 'No project')
            for key, bucket in per_project.items()
        ])[:25],
        'per_chat': by_cost([thread_item(thread_id, bucket) for thread_id, bucket in per_thread.items()])[:25],
        'per_user': by_cost([
            _finish(bucket, user_id=key, user_name=user_labels.get(key, key))
            for key, bucket in per_user.items()
        ])[:25],
        'per_model': by_cost([
            _finish(bucket, model=key) for key, bucket in per_model.items()
        ])[:25],
        'per_provider': by_cost([
            _finish(bucket, provider=key) for key, bucket in per_provider.items()
        ]),
        'recent_prompts': recent_prompts,
        'active_users': len([key for key in per_user if key != 'unknown']),
        'active_projects': len([key for key in per_project if key != '__none__']),
        'active_chats': len(per_thread),
    }
