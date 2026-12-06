"""Async task lifecycle for long-running hardware operations (M3).

Compiling firmware, running a native ESP32 simulation and sweeping Monte Carlo
fault injections all take far longer than one MCP tool call should block. Tools
that accept ``async: true`` hand the work to a ``TaskManager`` and return an
immediate handle::

    {"task_id": "...", "status": "working", "poll_interval_ms": 500}

The caller polls with the ``get_task_status`` tool (or cancels with
``cancel_task``). Tasks are recorded in-process and scoped to the session and
owner that started them, so one tenant can never read or cancel another
tenant's background work. Terminal states are ``completed``, ``failed`` and
``cancelled``; a poll of an unknown or foreign task answers honestly instead of
guessing.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable


class TaskState(str, Enum):
    """Lifecycle states of a background task."""

    WORKING = 'working'
    COMPLETED = 'completed'
    FAILED = 'failed'
    CANCELLED = 'cancelled'

    @property
    def terminal(self) -> bool:
        return self in TERMINAL_STATES


TERMINAL_STATES = frozenset({TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELLED})
TaskState.terminal  # documented alias; kept as an instance property


MAX_TRACKED_TASKS = 512
DEFAULT_POLL_INTERVAL_MS = 500


@dataclass
class Task:
    """One background hardware operation and its recorded outcome."""

    task_id: str
    name: str
    state: TaskState = TaskState.WORKING
    poll_interval_ms: int = DEFAULT_POLL_INTERVAL_MS
    project_id: str | None = None
    thread_id: str | None = None
    session_id: str | None = None
    owner_id: str | None = None
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    elapsed_ms: float | None = None
    result: Any = None
    error: str | None = None

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'task_id': self.task_id,
            'tool': self.name,
            'state': self.state.value,
            'status': self.state.value,
            'poll_interval_ms': self.poll_interval_ms,
            'project_id': self.project_id,
            'thread_id': self.thread_id,
            'created_at': self.created_at,
        }
        if self.state is TaskState.COMPLETED:
            payload['result'] = self.result
        if self.state is TaskState.FAILED:
            payload['error'] = self.error
        if self.state is TaskState.CANCELLED:
            payload['error'] = self.error or 'Task was cancelled before completion.'
        if self.elapsed_ms is not None:
            payload['elapsed_ms'] = self.elapsed_ms
        return payload


class TaskStore:
    """Bounded in-memory record of tasks and their pending futures."""

    def __init__(self) -> None:
        self._tasks: OrderedDict[str, Task] = OrderedDict()
        self._futures: dict[str, asyncio.Future] = {}

    def put(self, task: Task) -> None:
        self._tasks[task.task_id] = task
        while len(self._tasks) > MAX_TRACKED_TASKS:
            self._tasks.popitem(last=False)

    def get(self, task_id: str) -> Task | None:
        return self._tasks.get(task_id)

    def set_future(self, task_id: str, future: asyncio.Future) -> None:
        self._futures[task_id] = future

    def get_future(self, task_id: str) -> asyncio.Future | None:
        return self._futures.get(task_id)

    def drop_future(self, task_id: str) -> None:
        self._futures.pop(task_id, None)

    def list_for(self, *, session_id: str | None = None, owner_id: str | None = None,
                 name: str | None = None, project_id: str | None = None) -> list[Task]:
        tasks = []
        for task in reversed(self._tasks.values()):
            if session_id is not None and task.session_id != session_id:
                continue
            if owner_id is not None and task.owner_id != owner_id:
                continue
            if name is not None and task.name != name:
                continue
            if project_id is not None and task.project_id != project_id:
                continue
            tasks.append(task)
        return tasks


class TaskManager:
    """Starts background work and answers scoped status/cancel queries."""

    def __init__(self, store: TaskStore | None = None) -> None:
        self.store = store or TaskStore()

    def create_task(
        self,
        coro_factory: Callable[[], Awaitable[Any]],
        *,
        name: str = 'task',
        poll_interval_ms: int = DEFAULT_POLL_INTERVAL_MS,
        project_id: str | None = None,
        thread_id: str | None = None,
        session_id: str | None = None,
        owner_id: str | None = None,
    ) -> Task:
        task = Task(
            task_id=uuid.uuid4().hex,
            name=name,
            poll_interval_ms=max(50, int(poll_interval_ms or DEFAULT_POLL_INTERVAL_MS)),
            project_id=project_id,
            thread_id=thread_id,
            session_id=session_id,
            owner_id=owner_id,
        )
        self.store.put(task)
        loop = asyncio.get_running_loop()
        task.started_at = loop.time()
        future = loop.create_task(coro_factory())
        self.store.set_future(task.task_id, future)
        future.add_done_callback(lambda done, task_id=task.task_id: self._finalize(task_id, done))
        return task

    def _finalize(self, task_id: str, future: asyncio.Future) -> None:
        self.store.drop_future(task_id)
        task = self.store.get(task_id)
        if task is None:
            return
        if task.elapsed_ms is None and task.started_at is not None:
            task.elapsed_ms = round((asyncio.get_event_loop().time() - task.started_at) * 1000.0, 1)
        if task.state is not TaskState.WORKING:
            # cancel() already recorded the terminal decision.
            return
        if future.cancelled():
            task.state = TaskState.CANCELLED
            task.error = 'Task was cancelled before completion.'
        elif future.exception() is not None:
            task.state = TaskState.FAILED
            task.error = str(future.exception())
        else:
            task.state = TaskState.COMPLETED
            task.result = future.result()

    def _scoped(self, task: Task, session_id: str | None, owner_id: str | None) -> bool:
        """True when the caller may see this task's record.

        Only the identity the caller actually presents is checked: an MCP
        runtime always passes its own session/owner, so a foreign tenant is
        rejected, while a same-process poll without any identity (operator
        tooling, tests) is not treated as a different tenant.
        """
        if owner_id is not None and task.owner_id is not None and owner_id != task.owner_id:
            return False
        if session_id is not None and task.session_id is not None and session_id != task.session_id:
            return False
        return True

    def status(self, task_id: str, *, session_id: str | None = None,
               owner_id: str | None = None) -> dict[str, Any]:
        task = self.store.get(task_id)
        if task is None:
            return {'task_id': task_id, 'state': 'unknown', 'status': 'unknown',
                    'note': 'No such task. It may have expired from the bounded in-memory store.'}
        if not self._scoped(task, session_id, owner_id):
            return {'task_id': task_id, 'state': 'forbidden', 'status': 'forbidden',
                    'note': 'This task belongs to a different session or owner.'}
        return task.to_payload()

    def cancel(self, task_id: str, *, session_id: str | None = None,
               owner_id: str | None = None) -> dict[str, Any]:
        task = self.store.get(task_id)
        if task is None:
            return {'task_id': task_id, 'state': 'unknown', 'status': 'unknown',
                    'note': 'No such task to cancel.'}
        if not self._scoped(task, session_id, owner_id):
            return {'task_id': task_id, 'state': 'forbidden', 'status': 'forbidden',
                    'note': 'This task belongs to a different session or owner.'}
        if task.state in TERMINAL_STATES:
            return task.to_payload()
        task.state = TaskState.CANCELLED
        if task.elapsed_ms is None and task.started_at is not None:
            task.elapsed_ms = round((time.monotonic() - task.started_at) * 1000.0, 1)
        future = self.store.get_future(task_id)
        if future is not None and not future.done():
            future.cancel()
        self.store.drop_future(task_id)
        return task.to_payload()

    def list_tasks(self, *, session_id: str | None = None, owner_id: str | None = None,
                   name: str | None = None, project_id: str | None = None,
                   limit: int = 20) -> list[dict[str, Any]]:
        return [task.to_payload() for task in self.store.list_for(
            session_id=session_id, owner_id=owner_id, name=name, project_id=project_id)][:max(1, limit)]


task_manager = TaskManager()
"""Module singleton used by the MCP tool runtime."""
