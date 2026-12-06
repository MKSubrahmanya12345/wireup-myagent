"""Explicit, caller-scoped handles for stateless tool execution.

The MCP transport is stateless for correctness: a ``session_id`` is only a
routing key, and every substantive piece of state (the selected project, the
owner/tenant, simulation runs, draft circuits and testbench results) is resolved
from the persistent store keyed by an explicit handle rather than kept in
process-local memory. This module defines those handles and the helpers the
dispatch path, task manager and observation tools use to extract, validate and
render them.

Handles
-------
* ``project_id`` — the WireUp project the tool mutates or reads. Always the
  primary scope; every other handle is meaningless without it.
* ``thread_id``  — the saved agent conversation (``agent_threads``) the work is
  attributed to, so a remote agent box on another replica can resume it.
* ``sim_id``     — a single simulation / testbench run, so a client can poll a
  run it started without depending on which backend replica answered.

When a handle is absent the runtime falls back to its session-scoped view, which
is exactly how the in-process OpenCode bridge works today. The handles exist so
that a stateless, horizontally-scaled deployment can pin every call to the
right project/thread/run without shared memory.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# The three caller-scoped handles every long-running or stateful tool can carry.
HANDLE_KEYS = ('project_id', 'thread_id', 'sim_id')

# Keys that may arrive nested under a ``handles`` argument (for clients that
# prefer to group them) in addition to being top-level arguments.
NESTED_HANDLE_KEY = 'handles'


@dataclass
class CallerScope:
    """A resolved caller scope for one tool call."""

    project_id: str | None = None
    thread_id: str | None = None
    sim_id: str | None = None
    owner_id: str | None = None

    def as_dict(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if self.owner_id:
            out['owner_id'] = self.owner_id
        if self.project_id:
            out['project_id'] = self.project_id
        if self.thread_id:
            out['thread_id'] = self.thread_id
        if self.sim_id:
            out['sim_id'] = self.sim_id
        return out


def extract_handles(arguments: dict[str, Any] | None) -> dict[str, str]:
    """Pull ``project_id``/``thread_id``/``sim_id`` out of a tool call.

    Accepts them either as top-level keys or nested under a ``handles`` object.
    Returns only the handles that are present and non-empty so callers can merge
    the result with their session-scoped defaults.
    """
    arguments = arguments or {}
    found: dict[str, str] = {}
    source: dict[str, Any] = dict(arguments)
    nested = arguments.get(NESTED_HANDLE_KEY)
    if isinstance(nested, dict):
        source = {**arguments, **nested}
    for key in HANDLE_KEYS:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            found[key] = value.strip()
        elif isinstance(value, int):
            found[key] = str(value)
    return found


def validate_handles(handles: dict[str, str]) -> dict[str, str]:
    """Validate a handle set; raise ``ValueError`` on an inconsistent scope.

    A ``sim_id`` is meaningless without a ``project_id`` to anchor it, and a
    ``thread_id`` alone says nothing about which project is being edited, so the
    rules below keep the scope internally consistent before it reaches the store.
    """
    project_id = handles.get('project_id')
    thread_id = handles.get('thread_id')
    sim_id = handles.get('sim_id')
    if sim_id and not project_id:
        raise ValueError('sim_id requires a project_id.')
    if not project_id and (thread_id or sim_id):
        raise ValueError(
            'project_id is required whenever thread_id or sim_id is supplied.'
        )
    return {k: v for k, v in handles.items() if k in HANDLE_KEYS and v}


def scope_from(project_id: str | None, thread_id: str | None, sim_id: str | None,
               owner_id: str | None = None) -> CallerScope:
    """Build a :class:`CallerScope` from individual handle values."""
    return CallerScope(
        project_id=project_id,
        thread_id=thread_id,
        sim_id=sim_id,
        owner_id=owner_id,
    )


def simulation_handle(project_id: str, sim_id: str | None = None) -> str:
    """Render a stable, log-friendly handle for one simulation run."""
    if sim_id:
        return f'run:{project_id}:{sim_id}'
    return f'run:{project_id}'
