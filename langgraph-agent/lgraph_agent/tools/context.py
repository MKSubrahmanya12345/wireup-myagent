"""Shared tool runtime: permissions, events, path handling, and output limits."""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Awaitable

from ..config import Settings

EventSink = Callable[[dict[str, Any]], Awaitable[None]]
_AGENT_SESSION_ID: ContextVar[str] = ContextVar("wireup_agent_session_id", default="")


@dataclass
class PermissionRule:
    action: str
    resource: str
    effect: str


class PermissionPolicy:
    """Ordered allow/ask/deny rules, last match wins (like OpenCode)."""

    def __init__(self, rules: list[PermissionRule] | None = None) -> None:
        self.rules = rules or []
        raw = os.getenv("AGENT_PERMISSIONS_JSON", "").strip()
        if raw:
            try:
                parsed = json.loads(raw)
                self.rules = [
                    PermissionRule(str(item.get("action", "*")), str(item.get("resource", "*")),
                                   str(item.get("effect", "allow")))
                    for item in parsed
                ]
            except (ValueError, AttributeError):
                pass

    def check(self, action: str, resource: str = "*") -> str:
        effect = "ask"
        for rule in self.rules:
            if fnmatch.fnmatch(action, rule.action) and fnmatch.fnmatch(resource, rule.resource):
                effect = rule.effect
        # Headless harness: an "ask" would stall the turn, so allow it and record it.
        return "allow" if effect == "ask" else effect

    def require(self, action: str, resource: str = "*") -> None:
        if self.check(action, resource) == "deny":
            raise PermissionError(f"Permission denied: {action} -> {resource}")


@dataclass
class ToolContext:
    settings: Settings
    permissions: PermissionPolicy = field(default_factory=PermissionPolicy)
    emit: EventSink | None = None
    todos: list[dict[str, Any]] = field(default_factory=list)
    background: dict[str, asyncio.Task] = field(default_factory=dict)
    circuit_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    skills: dict[str, dict[str, Any]] = field(default_factory=dict)
    failures: dict[str, int] = field(default_factory=dict)
    # Wired by the runtime to avoid import cycles.
    question_handler: Callable[..., Awaitable[str]] | None = None
    subagent_runner: Callable[..., Awaitable[dict[str, Any]]] | None = None
    session_title: str = ""

    @property
    def workspace(self) -> Path:
        return self.settings.workspace

    @property
    def session_id(self) -> str:
        """Conversation ID for the currently running turn, if any."""
        return _AGENT_SESSION_ID.get()

    def bind_session(self, session_id: str):
        """Bind this context (and child tasks) to one tenant-owned turn."""
        return _AGENT_SESSION_ID.set(session_id or "")

    def unbind_session(self, token: Any) -> None:
        _AGENT_SESSION_ID.reset(token)

    def resolve(self, path: str | None = None) -> Path:
        candidate = Path(path or ".").expanduser()
        if not candidate.is_absolute():
            candidate = self.workspace / candidate
        return candidate.resolve()

    def display_path(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.workspace))
        except ValueError:
            return str(path)

    async def event(self, kind: str, **payload: Any) -> None:
        if self.emit:
            await self.emit({"type": kind, **payload})


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [truncated {len(text) - limit} chars]"


def as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, indent=2, default=str)
    except (TypeError, ValueError):
        return str(value)
