"""Async task lifecycle for long-running hardware operations.

Milestone 3 adds ``backend/wireup/agent/task_manager.py`` and wraps long-running
tools (``compile_firmware``, ``run_simulation``, ``run_physical_prototype``) so a
call can return an immediate ``task_id`` + ``poll_interval_ms`` and be polled via
``get_task_status`` / cancelled via ``cancel_task``. Synchronous callers that omit
``async`` keep blocking, so existing tests are unaffected.
"""

import asyncio

import pytest
from unittest.mock import AsyncMock

from backend.wireup.agent.task_manager import (
    TaskManager,
    TaskState,
    TaskStore,
    task_manager,
)
from backend.wireup.hardware.hardware import HardwareService
from backend.wireup.agent.mcp_tools import MCPToolRuntime


def _run(coro):
    return asyncio.run(coro)


async def _await_until(mgr, task_id, states, timeout=2.0):
    deadline = asyncio.get_event_loop().time() + timeout
    payload = None
    while asyncio.get_event_loop().time() < deadline:
        payload = mgr.status(task_id)
        if payload.get('state') in {s.value for s in states}:
            return payload
        await asyncio.sleep(0.005)
    return payload


def test_task_creation_and_completion():
    mgr = TaskManager(TaskStore())

    async def work():
        await asyncio.sleep(0.02)
        return {'compiled': True}

    async def body():
        task = mgr.create_task(work, name='compile_firmware', project_id='p1')
        assert task.state is TaskState.WORKING
        payload = await _await_until(mgr, task.task_id, (TaskState.COMPLETED,))
        assert payload['state'] == 'completed'
        assert payload['result'] == {'compiled': True}
        assert payload['elapsed_ms'] >= 0

    _run(body())


def test_task_failure_is_recorded():
    mgr = TaskManager(TaskStore())

    async def boom():
        raise ValueError('no such board')

    async def body():
        task = mgr.create_task(boom, name='compile_firmware')
        payload = await _await_until(mgr, task.task_id, (TaskState.FAILED,))
        assert payload['state'] == 'failed'
        assert 'no such board' in payload['error']

    _run(body())


def test_task_cancellation():
    mgr = TaskManager(TaskStore())

    async def long_running():
        await asyncio.sleep(10)

    async def body():
        task = mgr.create_task(long_running, name='run_simulation')
        cancelled = mgr.cancel(task.task_id)
        assert cancelled['state'] == 'cancelled'
        again = mgr.cancel(task.task_id)
        assert again['state'] == 'cancelled'

    _run(body())


def test_get_task_status_unknown_task():
    mgr = TaskManager(TaskStore())
    assert mgr.status('does-not-exist')['state'] == 'unknown'


def test_scope_forbids_cross_tenant_poll():
    mgr = TaskManager(TaskStore())

    async def work():
        return 1

    async def body():
        task = mgr.create_task(work, name='compile_firmware', owner_id='user:a')
        foreign = mgr.status(task.task_id, owner_id='user:b')
        assert foreign['state'] == 'forbidden'
        owner = mgr.status(task.task_id, owner_id='user:a')
        assert owner['state'] == 'working'

    _run(body())


def test_runtime_async_compile_returns_handle_then_completes(tmp_path):
    service = HardwareService(tmp_path)
    runtime = MCPToolRuntime(service=service, session_id='sess-1')

    async def fake_command(project_id, command, payload=None, runtime_token=None):
        if command == 'validate_circuit':
            return {'errors': []}
        if command == 'compile_firmware':
            return {
                'status': 'ok',
                'artifact': {
                    'id': 'art-1', 'format': 'hex', 'board': 'arduino-uno',
                    'source_revision': 1, 'project_revision': 1, 'url': '/x',
                },
                'revision': 2,
            }
        return {'status': 'ok'}

    service.command = AsyncMock(side_effect=fake_command)

    async def body():
        created = await runtime.dispatch('create_project', {'name': 'Async', 'board': 'arduino-uno'})
        assert created['status'] == 'created'
        handle = await runtime.dispatch('compile_firmware', {'async': True})
        assert 'task_id' in handle
        assert handle['status'] == 'working'
        assert handle['poll_interval_ms'] > 0
        payload = await _await_until(task_manager, handle['task_id'],
                                     (TaskState.COMPLETED, TaskState.FAILED))
        assert payload['state'] == 'completed'
        status = await runtime.dispatch('get_task_status', {'task_id': handle['task_id']})
        assert status['state'] == 'completed'

    _run(body())


def test_runtime_synchronous_compile_still_blocks(tmp_path):
    service = HardwareService(tmp_path)
    runtime = MCPToolRuntime(service=service)

    async def fake_command(project_id, command, payload=None, runtime_token=None):
        if command == 'validate_circuit':
            return {'errors': []}
        if command == 'compile_firmware':
            return {'status': 'ok', 'artifact': {'id': 'a', 'board': 'arduino-uno'}, 'revision': 2}
        return {'status': 'ok'}

    service.command = AsyncMock(side_effect=fake_command)

    async def body():
        created = await runtime.dispatch('create_project', {'name': 'Sync', 'board': 'arduino-uno'})
        assert created['status'] == 'created'
        result = await runtime.dispatch('compile_firmware', {})
        assert 'task_id' not in result
        assert result.get('status') == 'ok'

    _run(body())
