"""Rotation, lockouts and persistence for the free-model relay.

``RelayEngine`` keeps one slot per catalog model. Every upstream answer updates
the slot: failures lock it out for a status-aware cooldown (``cooldown_for``),
success resets it and advances the rotation cursor so the next turn starts with
the model that was *not* just used — that is what spreads free-tier quota
across the rotation. OpenCode's free-tier allowance is a policy decision, not a
throttle: ``is_policy_error`` recognises it, and the engine answers with a six
hour lockout instead of hammering every other free model with the same
account-level refusal.

State persists best-effort to a JSON file so a restart (a new container on
Render, for example) keeps serving the model that was working and keeps broken
ones locked out. An unwritable path (read-only filesystem) must never break
serving.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from relay.catalog import FreeModel

COOLDOWN_CAP_THROTTLE = 1800
COOLDOWN_CAP_SERVER = 600
POLICY_COOLDOWN_SECONDS = 6 * 3600


def cooldown_for(status: int | None, failures: int = 1, retry_after: str | None = None) -> int:
    """Seconds a model stays locked out after one failure.

    Throttling backs off exponentially and honours a numeric Retry-After;
    auth/billing failures lock the model out for hours because retrying sooner
    cannot succeed; server errors back off more gently with a lower cap.
    """
    if status == 429:
        if retry_after is not None:
            try:
                seconds = int(str(retry_after).strip())
            except (ValueError, TypeError):
                seconds = None
            if seconds is not None and seconds > 0:
                return min(seconds, COOLDOWN_CAP_THROTTLE)
        return min(60 * (2 ** max(0, failures - 1)), COOLDOWN_CAP_THROTTLE)
    if status is None:
        return 300
    if status in (401, 402, 403):
        return 6 * 3600
    if status == 404:
        return 3600
    if status == 400:
        return 900
    if status == 413:
        return 600
    if status >= 500:
        return min(30 * (2 ** max(0, failures - 1)), COOLDOWN_CAP_SERVER)
    return 300


def is_policy_error(body: str | None) -> bool:
    """True when an upstream refusal is an account-level free-tier limit."""
    text = str(body or '')
    return 'FreeUsageLimitError' in text or 'GoUsageLimitError' in text


@dataclass
class Slot:
    """One model's live state inside the rotation."""

    model: FreeModel
    failures: int = 0
    locked_until: float | None = None
    last_status: int | None = None
    last_error: str | None = None
    policy: bool = False

    @property
    def id(self) -> str:
        return self.model.id


@dataclass
class Plan:
    """An ordered list of slots to try for one request."""

    slots: list[Slot] = field(default_factory=list)
    degraded: bool = False

    @property
    def ids(self) -> list[str]:
        return [slot.id for slot in self.slots]

    def __bool__(self) -> bool:
        return bool(self.slots)


class RelayEngine:
    """The rotation state machine behind the relay."""

    def __init__(self, models: list[FreeModel], *, state_path: str | Path | None = None,
                 clock: Callable[[], float] | None = None, environ: dict[str, str] | None = None) -> None:
        self.models = list(models)
        self.slots: list[Slot] = [Slot(model) for model in self.models]
        self._by_id: dict[str, Slot] = {}
        for slot in self.slots:
            self._by_id[slot.model.id] = slot
            for alias in slot.model.aliases:
                self._by_id.setdefault(alias, slot)
        self.clock = clock or time.monotonic
        self.environ = dict(environ or {})
        self.state_path = state_path
        self.serving: str | None = None
        self.switches = 0
        self.failovers = 0
        self.degraded_serves = 0
        self.cursor = 0
        self._load_state()

    # --- lookup ------------------------------------------------------------
    def by_id(self, identifier: str | None) -> Slot | None:
        if not isinstance(identifier, str):
            return None
        return self._by_id.get(identifier)

    def usable(self) -> list[FreeModel]:
        """Models whose credential is present in the environment."""
        return [model for model in self.models if model.configured(self.environ)]

    def _unlocked(self, now: float) -> list[Slot]:
        configured = {model.id for model in self.usable()}
        return [slot for slot in self.slots
                if slot.id in configured and (slot.locked_until is None or slot.locked_until <= now)]

    # --- rotation ----------------------------------------------------------
    def plan(self, requested: str | None = None) -> Plan:
        """Order the slots to try for one request.

        The rotation starts at the cursor (the model after the last success),
        skips locked-out slots, and pins an explicitly requested model first.
        When every configured model is locked, the one freeing up soonest is
        forced through and the plan is marked degraded.
        """
        now = self.clock()
        free = self._unlocked(now)
        if not free:
            locked = [slot for slot in self.slots
                      if slot.id in {model.id for model in self.usable()} and slot.locked_until is not None]
            if locked:
                soonest = min(locked, key=lambda slot: slot.locked_until or 0.0)
                return Plan(slots=[soonest], degraded=True)
            return Plan()
        ordered = self.slots[self.cursor:] + self.slots[:self.cursor]
        ordered = [slot for slot in ordered if slot in free]
        preferred = self.by_id(requested)
        if preferred is not None and preferred in free:
            ordered = [preferred] + [slot for slot in ordered if slot is not preferred]
        return Plan(slots=ordered)

    def note_failure(self, slot: Slot, status: int | None, message: str,
                     retry_after: str | None = None, policy: bool = False) -> int:
        """Record one failed attempt; returns the applied cooldown in seconds."""
        slot.failures += 1
        cooldown = POLICY_COOLDOWN_SECONDS if policy else cooldown_for(
            status, failures=slot.failures, retry_after=retry_after)
        slot.locked_until = self.clock() + cooldown
        slot.last_status = status
        slot.last_error = str(message or '')[:2000]
        if policy:
            slot.policy = True
        self._save_state()
        return cooldown

    def note_success(self, slot: Slot) -> None:
        """Record success: the model is healthy again and the cursor advances."""
        slot.failures = 0
        slot.locked_until = None
        slot.policy = False
        if self.serving is not None and self.serving != slot.id:
            self.switches += 1
        self.serving = slot.id
        if self.slots:
            self.cursor = (self.slots.index(slot) + 1) % len(self.slots)
        self._save_state()

    def note_failover(self) -> None:
        """One request needed more than one model before answering."""
        self.failovers += 1
        self._save_state()

    def note_degraded(self) -> None:
        """One request was served by a forced, still-locked slot."""
        self.degraded_serves += 1
        self._save_state()

    def reset(self, ids: list[str] | None = None) -> list[str]:
        """Clear lockouts (and policy flags) so the operator can recover."""
        cleared: list[str] = []
        for slot in self.slots:
            if ids is None or slot.id in ids:
                slot.failures = 0
                slot.locked_until = None
                slot.policy = False
                slot.last_status = None
                slot.last_error = None
                cleared.append(slot.id)
        self._save_state()
        return cleared

    # --- snapshot ----------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        """Operator-facing state. Never contains credentials or endpoints."""
        now = self.clock()
        configured = {model.id for model in self.usable()}
        available = [slot.id for slot in self.slots
                     if slot.id in configured and (slot.locked_until is None or slot.locked_until <= now)]
        locked = []
        models = []
        for slot in self.slots:
            if slot.id not in configured:
                continue
            retry_in = 0
            if slot.locked_until is not None:
                retry_in = max(0.0, round(slot.locked_until - now, 1))
                if slot.locked_until > now:
                    locked.append({'id': slot.id, 'status': slot.last_status,
                                   'retry_in': retry_in, 'policy': slot.policy})
            models.append({'id': slot.id, 'policy': slot.policy, 'retry_in': retry_in,
                           'failures': slot.failures})
        policy_blocked = bool(configured) and all(
            slot.policy for slot in self.slots if slot.id in configured)
        return {
            'rotation': [model.id for model in self.models],
            'available': available,
            'serving': self.serving,
            'switches': self.switches,
            'failovers': self.failovers,
            'degraded_serves': self.degraded_serves,
            'locked': locked,
            'models': models,
            'policy_blocked': policy_blocked,
        }

    # --- persistence -------------------------------------------------------
    def _save_state(self) -> None:
        if not self.state_path:
            return
        try:
            locked = {}
            for slot in self.slots:
                if slot.locked_until is not None or slot.policy or slot.failures:
                    locked[slot.id] = {
                        'until': slot.locked_until,
                        'status': slot.last_status,
                        'policy': slot.policy,
                        'failures': slot.failures,
                    }
            payload = {
                'serving': self.serving,
                'switches': self.switches,
                'failovers': self.failovers,
                'degraded_serves': self.degraded_serves,
                'cursor': self.cursor,
                'locked': locked,
            }
            Path(self.state_path).write_text(json.dumps(payload), encoding='utf-8')
        except OSError:
            # Render's filesystem can be read-only; persistence is best-effort.
            pass

    def _load_state(self) -> None:
        if not self.state_path:
            return
        try:
            raw = json.loads(Path(self.state_path).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        self.serving = raw.get('serving') if isinstance(raw.get('serving'), str) else None
        self.switches = int(raw.get('switches') or 0)
        self.failovers = int(raw.get('failovers') or 0)
        self.degraded_serves = int(raw.get('degraded_serves') or 0)
        self.cursor = int(raw.get('cursor') or 0) % max(1, len(self.slots))
        locked = raw.get('locked') or {}
        if isinstance(locked, dict):
            for identifier, record in locked.items():
                slot = self.by_id(identifier)
                if slot is None or not isinstance(record, dict):
                    continue
                slot.locked_until = record.get('until')
                slot.last_status = record.get('status')
                slot.policy = bool(record.get('policy'))
                slot.failures = int(record.get('failures') or 0)
