"""Tests for the domain-scoped tool registry and scoped discovery.

The catalog was extracted from ``mcp_tools.py`` into the
``backend.wireup.agent.tools`` package. Importing it must (a) keep the full
catalog identical for backward compatibility and (b) expose domain-scoped
discovery that the stdio server, HTTP transport and agent box can use to
narrow the tool set to the active task mode.
"""

import pytest

from backend.wireup.agent import mcp_tools
from backend.wireup.agent.tools import (
    DOMAIN_OF,
    DOMAINS,
    TASK_MODES,
    ALL_TOOL_NAMES,
    resolve_tool_names,
    scoped_tool_definitions,
)
from backend.wireup.agent.mcp_server import handle_message


def test_backwards_compatible_imports_are_intact():
    # Everything the existing callers import from mcp_tools still resolves.
    assert isinstance(mcp_tools.TOOL_DEFINITIONS, list)
    assert mcp_tools.TOOL_COUNT == len(mcp_tools.TOOL_DEFINITIONS) >= 51
    assert mcp_tools.INSTRUCTIONS
    assert mcp_tools.MCPRegistry is not None
    assert mcp_tools.MCPToolRuntime is not None


def test_full_registry_is_default_and_complete():
    assert set(ALL_TOOL_NAMES) == {t['name'] for t in mcp_tools.TOOL_DEFINITIONS}
    # Every tool is assigned to exactly one domain.
    assert len(DOMAIN_OF) == len(ALL_TOOL_NAMES)
    for name in ALL_TOOL_NAMES:
        assert DOMAIN_OF[name] in DOMAINS


def test_domains_cover_every_named_module():
    for module in ('base', 'wiring', 'firmware', 'simulation', 'software', 'faults'):
        assert module in DOMAINS
        assert DOMAINS[module]


def test_scoped_discovery_narrows_by_task_mode():
    wiring = set(resolve_tool_names(task_mode='wiring', full=False))
    assert 'wire_circuit' in wiring
    assert 'compile_firmware' not in wiring
    # base tools are always included alongside a task mode
    assert 'status' in wiring and 'read_project' in wiring


def test_scoped_discovery_narrows_by_explicit_scope():
    sim = set(resolve_tool_names(scope={'simulation'}, full=False))
    assert 'run_simulation' in sim
    assert 'wire_circuit' not in sim
    # scope omits base unless requested
    assert 'status' not in sim


def test_full_flag_returns_everything_regardless_of_scope():
    names = resolve_tool_names(task_mode='wiring', scope={'faults'}, full=True)
    assert set(names) == set(ALL_TOOL_NAMES)


def test_unknown_task_mode_falls_back_to_full():
    names = resolve_tool_names(task_mode='does-not-exist', full=False)
    assert set(names) == set(ALL_TOOL_NAMES)


def test_scoped_tool_definitions_match_the_full_set_when_full():
    scoped = scoped_tool_definitions(full=True)
    assert {t['name'] for t in scoped} == {t['name'] for t in mcp_tools.TOOL_DEFINITIONS}


def test_stdio_tools_list_defaults_to_full_catalog():
    response = handle_message({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
    tools = response['result']['tools']
    assert {t['name'] for t in tools} == {t['name'] for t in mcp_tools.TOOL_DEFINITIONS}


def test_stdio_tools_list_can_scope_by_task_mode():
    response = handle_message({
        'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list',
        'params': {'task_mode': 'wiring'},
    })
    tools = response['result']['tools']
    names = {t['name'] for t in tools}
    assert 'wire_circuit' in names
    assert 'compile_firmware' not in names
    assert response['result']['full'] is False
