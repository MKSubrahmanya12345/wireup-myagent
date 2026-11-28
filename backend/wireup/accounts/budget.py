"""Per-account spend caps for metered (AWS) agent usage.

WireUp's paid models run on **the deployment owner's** AWS account, so spend
has to be bounded per human, not per deployment. This module is the single
place that answers three questions:

    how much has this account spent?   ``spend_for_user``
    what is its ceiling right now?     ``budget_state``
    may it start another paid turn?    ``enforce`` (raises HTTP 402)

Design decisions, in the order they matter:

* **The cap is a lifetime TOTAL, not a top-up.** An account with a 10 USD cap
  that has spent 5 has 5 left. Setting the cap to 15 later gives it a 15 USD
  lifetime ceiling, not 10 + 15. That is what makes the admin panel honest:
  the number you type is the number the account may ever spend.
* **Spend is derived, never stored.** ``agent_messages.cost_usd`` is already
  the append-only per-turn ledger (see ``backend/usage_pricing.py``), so the
  admin panel is live by construction: reload after a turn and the new spend
  is there. A cached column would drift and would need its own repair job.
* **Unpriced turns are counted, not billed.** When neither OpenCode nor the
  local price table can price a model the row keeps exact token counts and a
  NULL cost. Those prompts show up as ``unpriced_prompts`` so an operator can
  see that a model is unmetered instead of believing the spend is complete.
* **Enforcement is a cheap pre-flight check.** One aggregate query before a
  turn starts. There is no reservation: a single turn can overshoot the cap
  slightly (the ceiling is enforced on the *next* turn), which is the right
  trade for a small deployment — a reservation system needs a write on every
  turn and a sweeper for abandoned ones.

Configuration
-------------
``WIREUP_DEFAULT_BUDGET_USD``  lifetime cap for accounts with no explicit
                               value (default ``10.0``; ``-1`` = unlimited).
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.wireup.core.db_models import AgentMessage, AgentThread, User

logger = logging.getLogger('wireup.budget')

UNLIMITED = -1.0

DEFAULT_BUDGET_USD = 10.0

_TOKEN_FIELDS = (
    'input_tokens',
    'output_tokens',
    'reasoning_tokens',
    'cache_read_tokens',
    'cache_write_tokens',
)


def default_budget_usd() -> float:
    """Deployment-wide lifetime cap for accounts without an explicit one."""

    raw = (os.getenv('WIREUP_DEFAULT_BUDGET_USD', '') or '').strip()
    if not raw:
        return DEFAULT_BUDGET_USD
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_BUDGET_USD
    if value < 0:
        return UNLIMITED
    return value


def budget_for(user: Optional[User]) -> float:
    """Resolve one account's lifetime ceiling in USD."""

    explicit = getattr(user, 'aws_budget_usd', None)
    if explicit is None:
        return default_budget_usd()
    try:
        value = float(explicit)
    except (TypeError, ValueError):
        return default_budget_usd()
    if value < 0:
        return UNLIMITED
    return value


def owner_variants(user_id: Any) -> tuple[str, ...]:
    """The legacy and current shapes ``AgentThread.owner`` may hold.

    Browser conversations store ``user:<uuid>``; rows written before the
    namespace existed store the bare uuid. Both belong to the same human.
    """

    text = str(user_id)
    return (f'user:{text}', text) if not text.startswith('user:') else (text, text.removeprefix('user:'))


async def spend_for_user(db: AsyncSession, user_id: Any, *, days: Optional[int] = None) -> dict[str, Any]:
    """Aggregate one account's metered spend from the per-turn ledger."""

    owners = owner_variants(user_id)
    since = None
    if days:
        since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=max(1, int(days)))

    try:
        return await _spend_query(db, owners, since)
    except SQLAlchemyError:
        # An install that has not run the usage-ledger migration (or a database
        # that is momentarily unreachable) must not take the admin panel — or a
        # user's turn — down. Report "unknown" and let enforcement fail open:
        # the cap is a billing guard, never an availability gate.
        logger.warning('spend ledger unavailable for user=%s', user_id, exc_info=True)
        return {
            'prompts': 0, 'spent_usd': 0.0, 'total_tokens': 0,
            'unpriced_prompts': 0, 'last_at': None, 'unavailable': True,
        }


async def _spend_query(db: AsyncSession, owners: tuple[str, ...], since) -> dict[str, Any]:
    stmt = (
        select(
            func.count(AgentMessage.id),
            func.coalesce(func.sum(AgentMessage.cost_usd), 0.0),
            func.sum(
                func.coalesce(AgentMessage.input_tokens, 0)
                + func.coalesce(AgentMessage.output_tokens, 0)
                + func.coalesce(AgentMessage.reasoning_tokens, 0)
                + func.coalesce(AgentMessage.cache_read_tokens, 0)
                + func.coalesce(AgentMessage.cache_write_tokens, 0)
            ),
        )
        .select_from(AgentMessage)
        .join(AgentThread, AgentThread.id == AgentMessage.thread_id)
        .where(AgentMessage.role == 'assistant', AgentThread.owner.in_(owners))
    )
    if since is not None:
        stmt = stmt.where(AgentMessage.created_at >= since)

    prompts, spent, tokens = (await db.execute(stmt)).one()
    prompts = int(prompts or 0)
    spent = float(spent or 0.0)
    tokens = int(tokens or 0)

    unpriced = (await db.execute(
        select(func.count(AgentMessage.id))
        .select_from(AgentMessage)
        .join(AgentThread, AgentThread.id == AgentMessage.thread_id)
        .where(
            AgentMessage.role == 'assistant',
            AgentThread.owner.in_(owners),
            AgentMessage.cost_usd.is_(None),
        )
    )).scalar() or 0

    last_row = (await db.execute(
        select(func.max(AgentMessage.created_at))
        .select_from(AgentMessage)
        .join(AgentThread, AgentThread.id == AgentMessage.thread_id)
        .where(AgentMessage.role == 'assistant', AgentThread.owner.in_(owners))
    )).scalar()

    return {
        'prompts': prompts,
        'spent_usd': round(spent, 6),
        'total_tokens': tokens,
        'unpriced_prompts': int(unpriced or 0),
        'last_at': last_row.isoformat() + 'Z' if last_row is not None else None,
    }


def _state(budget_usd: float, spend: dict[str, Any]) -> dict[str, Any]:
    spent = float(spend.get('spent_usd') or 0.0)
    unlimited = budget_usd == UNLIMITED
    remaining = None if unlimited else round(max(0.0, budget_usd - spent), 6)
    return {
        'budget_usd': None if unlimited else round(budget_usd, 6),
        'unlimited': unlimited,
        # True when the per-turn ledger could not be read; the panel shows the
        # spend as unknown instead of a confident zero.
        'spend_unavailable': bool(spend.get('unavailable')),
        'spent_usd': spent,
        'remaining_usd': remaining,
        'percent_used': None if unlimited else (round(min(100.0, spent / budget_usd * 100.0), 2) if budget_usd > 0 else (100.0 if spent > 0 else 0.0)),
        'exhausted': False if unlimited else spent >= budget_usd,
        'prompts': spend.get('prompts', 0),
        'total_tokens': spend.get('total_tokens', 0),
        'unpriced_prompts': spend.get('unpriced_prompts', 0),
        'last_at': spend.get('last_at'),
    }


async def budget_state(db: AsyncSession, user: User) -> dict[str, Any]:
    """Live ceiling + spend for one account (what the admin panel renders)."""

    spend = await spend_for_user(db, user.id)
    return _state(budget_for(user), spend)


async def budget_state_for_owner(db: AsyncSession, owner: Optional[str]) -> Optional[dict[str, Any]]:
    """Resolve an ``AgentThread.owner`` string into a budget state, if it is a user."""

    if not owner or not isinstance(owner, str):
        return None
    raw = owner.removeprefix('user:') if owner.startswith('user:') else owner
    import uuid as _uuid

    try:
        user_uuid = _uuid.UUID(raw)
    except (ValueError, AttributeError, TypeError):
        return None
    user = (await db.execute(select(User).where(User.id == user_uuid))).scalars().first()
    if user is None:
        return None
    return await budget_state(db, user)


def exhausted_detail(state: dict[str, Any]) -> str:
    spent = f"${state['spent_usd']:.2f}"
    cap = f"${state['budget_usd']:.2f}"
    return (
        f'This account has spent {spent} of its {cap} usage allowance, so paid '
        '(AWS Bedrock) models are paused. Ask the WireUp administrator to raise '
        'the allowance, or switch the chat to the free OpenCode provider.'
    )


async def enforce_for_owner(db: AsyncSession, owner: Optional[str]) -> Optional[dict[str, Any]]:
    """Block a metered turn when the account is at or over its lifetime cap.

    Unknown owners (local loopback sessions, service tokens, MCP callers that
    are not a user row) are intentionally allowed through: the cap protects
    the deployment owner's AWS bill, and those callers cannot be attributed
    to an account anyway.
    """

    state = await budget_state_for_owner(db, owner)
    if state is None:
        return None
    if state['exhausted']:
        raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=exhausted_detail(state))
    return state


async def enforce_for_user(db: AsyncSession, user: User) -> dict[str, Any]:
    """Same check, for call sites that already hold the ``User`` row."""

    state = await budget_state(db, user)
    if state['exhausted']:
        raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=exhausted_detail(state))
    return state


async def budget_rollup(db: AsyncSession, *, limit: int = 200) -> dict[str, Any]:
    """Every account's ceiling and spend in one payload for the admin panel."""

    users = (await db.execute(select(User).order_by(User.created_at.desc()).limit(limit))).scalars().all()
    rows = []
    totals = {'budget_usd': 0.0, 'spent_usd': 0.0, 'limited_accounts': 0, 'exhausted_accounts': 0}
    for user in users:
        state = await budget_state(db, user)
        if not state['unlimited']:
            totals['budget_usd'] += float(state['budget_usd'] or 0.0)
            totals['limited_accounts'] += 1
            if state['exhausted']:
                totals['exhausted_accounts'] += 1
        totals['spent_usd'] += float(state['spent_usd'] or 0.0)
        rows.append({
            'id': str(user.id),
            'email': user.email,
            'full_name': user.full_name,
            'role': user.role,
            'is_active': bool(user.is_active),
            'approval_status': user.approval_status,
            **state,
        })
    rows.sort(key=lambda row: (-(row['spent_usd'] or 0.0), row['email']))
    totals['budget_usd'] = round(totals['budget_usd'], 6)
    totals['spent_usd'] = round(totals['spent_usd'], 6)
    return {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'default_budget_usd': None if default_budget_usd() == UNLIMITED else default_budget_usd(),
        'accounts': rows,
        'totals': totals,
    }
