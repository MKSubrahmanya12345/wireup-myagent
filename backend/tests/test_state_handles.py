"""Stateless transport: explicit caller-scoped handles.

Milestone 2 makes the HTTP transport resolve simulation runs, draft circuits and
testbench state from explicit handles (``project_id``/``thread_id``/``sim_id``)
rather than relying on process-local session memory. This test exercises the
handle extraction/validation helpers and the stateless dispatch path.
"""

import pytest

from backend.wireup.agent.state_handles import (
    CallerScope,
    extract_handles,
    simulation_handle,
    validate_handles,
)
from backend.wireup.hardware.hardware import HardwareService
from backend.wireup.agent.mcp_tools import MCPToolRuntime


def test_extract_handles_from_top_level_args():
    args = {'project_id': 'p1', 'sim_id': 'run-7', 'expression': '1+1'}
    assert extract_handles(args) == {'project_id': 'p1', 'sim_id': 'run-7'}


def test_extract_handles_from_nested_handles_object():
    args = {'handles': {'project_id': 'p2', 'thread_id': 't9'}, 'name': 'x'}
    assert extract_handles(args) == {'project_id': 'p2', 'thread_id': 't9'}


def test_extract_handles_ignores_empty():
    assert extract_handles({'project_id': '', 'foo': 'bar'}) == {}


def test_validate_handles_requires_project_with_sim_or_thread():
    with pytest.raises(ValueError, match='sim_id requires'):
        validate_handles({'sim_id': 'run-1'})
    with pytest.raises(ValueError, match='project_id is required'):
        validate_handles({'thread_id': 't1'})
    # sim_id requires project_id (even when project_id is explicitly absent)
    with pytest.raises(ValueError, match='sim_id requires'):
        validate_handles({'sim_id': 'run-1', 'project_id': None})
    assert validate_handles({'project_id': 'p', 'sim_id': 'run-1'}) == {
        'project_id': 'p', 'sim_id': 'run-1'}


def test_simulation_handle_rendering():
    assert simulation_handle('p1') == 'run:p1'
    assert simulation_handle('p1', 's2') == 'run:p1:s2'


def test_dispatch_captures_explicit_handles_statelessly(tmp_path):
    """Explicit handles are recorded on the runtime without breaking default flow."""
    runtime = MCPToolRuntime(service=HardwareService(tmp_path))
    # No handles supplied -> caller_handles carries only the owner (default view).
    assert runtime.caller_handles.owner_id is None

    async def run():
        created = await runtime.dispatch(
            'create_project', {'name': 'H', 'board': 'arduino-uno'},
            project_id='explicit-p', thread_id='thread-1', sim_id='sim-1',
        )
        assert created['status'] == 'created'
        # The explicit handles were captured for downstream attribution. Note
        # create_project mints its own project id, so the handle is independent
        # of (and not reassigned to) the created project.
        assert runtime.caller_handles.project_id == 'explicit-p'
        assert runtime.caller_handles.thread_id == 'thread-1'
        assert runtime.caller_handles.sim_id == 'sim-1'

    import asyncio
    asyncio.run(run())


def test_dispatch_without_handles_keeps_backward_compatible_view(tmp_path):
    runtime = MCPToolRuntime(service=HardwareService(tmp_path))

    async def run():
        created = await runtime.dispatch('create_project', {'name': 'H2', 'board': 'arduino-uno'})
        assert created['status'] == 'created'
        # No handle was supplied, so the runtime still works from its own state.
        assert runtime.project_id == created['project']['id']
        assert runtime.caller_handles.sim_id is None

    import asyncio
    asyncio.run(run())
