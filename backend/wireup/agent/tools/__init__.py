"""Unified MCP tool registry router.

Aggregates the verbatim catalog (``catalog.py``) with the domain-scoped
registries (``base``, ``wiring``, ``firmware``, ``simulation``, ``software``,
``faults``) into a single source of truth and adds *scoped tool discovery*.

Scoped discovery lets a caller (the stdio server, the HTTP transport, the
OpenCode agent box, or the Bedrock provider) request only the tools relevant
to the active workspace / task mode, instead of the full 60+ tool catalog.
The full registry remains the default so existing clients and tests are
unaffected, and any caller can opt back into the full set with ``full=True``.
"""

from __future__ import annotations

from typing import Any, Iterable

from backend.wireup.agent.tools import base, faults, firmware, simulation, software, wiring
from backend.wireup.agent.tools.catalog import (
    INSTRUCTIONS,
    TOOL_COUNT,
    TOOL_DEFINITIONS,
    TOOL_NAMES,
    _DESCRIPTIONS,
    _MUTATIONS,
    _NATIVE_TOOLS,
    _OBSERVATIONS,
    _READ_FIRST,
    _SCHEMAS,
    _inline_schema,
    _object,
    tool_definitions,
)

# --- Domain membership -----------------------------------------------------
# Each domain module declares the tool names it owns. Aggregating them here
# gives us a stable name -> domain map used by every scoped-discovery call.
_DOMAIN_MODULES = (base, wiring, firmware, simulation, software, faults)

DOMAINS: dict[str, tuple[str, ...]] = {
    module.DOMAIN: tuple(module.NAMES) for module in _DOMAIN_MODULES
}

DOMAIN_OF: dict[str, str] = {
    name: domain
    for domain, names in DOMAINS.items()
    for name in names
}

# All known tool names across every domain (native + schema-backed), in catalog
# order (native tools first, then _SCHEMAS order). This is the full registry.
_ALL_ORDER = [item[0] for item in _NATIVE_TOOLS] + list(TOOL_NAMES)
ALL_TOOL_NAMES: tuple[str, ...] = tuple(_ALL_ORDER)

# ``'full'`` exposes every domain; task modes expose their domain plus ``base``
# (project/selection/catalog tools are needed by every workflow).
TASK_MODES: dict[str, frozenset[str]] = {
    'full': frozenset(DOMAINS),
    'base': frozenset({'base'}),
    'wiring': frozenset({'base', 'wiring'}),
    'firmware': frozenset({'base', 'firmware'}),
    'simulation': frozenset({'base', 'simulation'}),
    'software': frozenset({'base', 'software'}),
    'faults': frozenset({'base', 'faults'}),
}


def resolve_domains(*, task_mode: str | None = None, scope: Iterable[str] | None = None) -> frozenset[str]:
    """Return the set of domains a discovery request should expose.

    Precedence: explicit ``scope`` > ``task_mode`` > full registry. An empty or
    unknown scope/task_mode falls back to the full registry so callers never
    receive an empty tool set by accident.
    """
    if scope is not None:
        requested = frozenset(scope)
        if requested:
            return requested & frozenset(DOMAINS) or frozenset(DOMAINS)
        return frozenset(DOMAINS)
    if task_mode is not None:
        return TASK_MODES.get(task_mode, frozenset(DOMAINS))
    return frozenset(DOMAINS)


def resolve_tool_names(
    *,
    task_mode: str | None = None,
    scope: Iterable[str] | None = None,
    full: bool = True,
) -> list[str]:
    """Return the tool names for a discovery request.

    By default (``full=True``) this returns the complete catalog in catalog
    order so existing clients and tests see every tool. Pass ``full=False``
    together with ``task_mode``/``scope`` to narrow the result to a domain set.
    """
    if full:
        return list(ALL_TOOL_NAMES)
    domains = resolve_domains(task_mode=task_mode, scope=scope)
    return [name for name in ALL_TOOL_NAMES if DOMAIN_OF.get(name) in domains]


def scoped_tool_definitions(
    *,
    task_mode: str | None = None,
    scope: Iterable[str] | None = None,
    full: bool = True,
) -> list[dict[str, Any]]:
    """Return tool definitions (name/description/inputSchema) for a request."""
    names = set(resolve_tool_names(task_mode=task_mode, scope=scope, full=full))
    return [tool for tool in TOOL_DEFINITIONS if tool['name'] in names]


def domains_for_tool(name: str) -> str | None:
    """Return the domain a tool belongs to (or ``None`` if unknown)."""
    return DOMAIN_OF.get(name)


__all__ = [
    'INSTRUCTIONS',
    'TOOL_DEFINITIONS',
    'TOOL_COUNT',
    'TOOL_NAMES',
    'ALL_TOOL_NAMES',
    'DOMAINS',
    'DOMAIN_OF',
    'TASK_MODES',
    'tool_definitions',
    '_SCHEMAS',
    '_DESCRIPTIONS',
    '_NATIVE_TOOLS',
    '_MUTATIONS',
    '_READ_FIRST',
    '_OBSERVATIONS',
    '_inline_schema',
    '_object',
    'resolve_domains',
    'resolve_tool_names',
    'scoped_tool_definitions',
    'domains_for_tool',
]
