"""Unified tool-input validation with self-correcting error payloads (M5).

Every WireUp tool invocation — Bedrock Converse, the OpenAI-compatible Mantle
bridge, and the local OpenCode path (stdio MCP server and ``/api/mcp/call``/
``/api/mcp/http``) — funnels through ``MCPToolRuntime.dispatch``. This module is
the shared validation wrapper used there: arguments are checked against the one
Pydantic schema per tool (``tools/catalog.py``), and every failure becomes one
structured payload the model can act on in its next turn — the failing argument
paths, a compact schema summary, and valid options for the active context
(valid board ids, valid GPIO pins for the active board, valid pin names for the
referenced components) — so the model self-corrects instead of looping on the
same bad arguments.
"""

from __future__ import annotations

import json
from typing import Any

MAX_ISSUES = 6
MAX_ISSUE_INPUT_CHARS = 120
MAX_OPTION_VALUES = 48
MAX_COMPONENTS = 4

BOARD_TOOLS = frozenset({'create_project', 'set_board'})
PIN_HINT_MARKERS = ('Unknown component pin', 'unavailable pin layout')
BOARD_HINT_MARKERS = ('Unsupported board',)


def _truncate(value: Any, limit: int = MAX_ISSUE_INPUT_CHARS) -> Any:
    # Scalars are echoed verbatim so the model sees exactly what it sent;
    # longer strings and nested structures are stringified and clipped.
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= limit else text[:limit] + '…'


def schema_issues(error: Exception) -> list[dict[str, Any]]:
    """Flatten a pydantic ValidationError into bounded, path-addressed issues."""
    issues: list[dict[str, Any]] = []
    for item in error.errors()[:MAX_ISSUES]:
        loc = item.get('loc') or ()
        issues.append({
            'path': '.'.join(str(part) for part in loc) or '(root)',
            'message': item.get('msg') or 'invalid value',
            'input': _truncate(item.get('input')) if item.get('input') is not None else None,
        })
    return issues


def schema_summary(model: type) -> dict[str, Any]:
    """Compact per-property constraints (type/enum/bounds) for one tool schema."""
    summary: dict[str, Any] = {}
    properties = model.model_json_schema(by_alias=True).get('properties') or {}
    for prop, spec in properties.items():
        if not isinstance(spec, dict):
            continue
        entry: dict[str, Any] = {}
        if spec.get('type'):
            entry['type'] = spec['type']
        if spec.get('enum'):
            entry['enum'] = list(spec['enum'])[:MAX_OPTION_VALUES]
        for key in ('minimum', 'maximum', 'minLength', 'maxLength'):
            if key in spec:
                entry[key] = spec[key]
        if entry:
            summary[prop] = entry
    return summary


def board_options() -> dict[str, Any]:
    """Valid board ids plus their accepted aliases."""
    from backend.wireup.hardware.hardware import BOARD_ALIASES, BOARD_CONFIG

    return {
        'boards': sorted(BOARD_CONFIG)[:MAX_OPTION_VALUES],
        'board_aliases': dict(BOARD_ALIASES),
    }


def board_pins(board_id: str | None) -> list[str] | None:
    """Valid pin names for one board (resolved through its aliases)."""
    if not isinstance(board_id, str) or not board_id:
        return None
    from backend.wireup.hardware.hardware import BOARD_ALIASES, PIN_LAYOUTS

    pins = PIN_LAYOUTS.get(BOARD_ALIASES.get(board_id, board_id))
    return list(pins)[:MAX_OPTION_VALUES] if pins else None


def component_pin_options(types: list[str]) -> dict[str, list[str]]:
    """Valid pin names for component types, from layouts and the verified catalog."""
    from backend.wireup.hardware.hardware import PIN_LAYOUTS, load_component_pins

    catalog = load_component_pins()
    options: dict[str, list[str]] = {}
    for kind in list(dict.fromkeys(types))[:MAX_COMPONENTS]:
        if not isinstance(kind, str):
            continue
        if kind in PIN_LAYOUTS:
            options[kind] = list(PIN_LAYOUTS[kind])[:MAX_OPTION_VALUES]
        elif kind in catalog:
            options[kind] = [pin['name'] for pin in catalog[kind]['pins']][:MAX_OPTION_VALUES]
    return options


def _active_board(runtime: Any) -> str | None:
    board = getattr(runtime, 'selected_board', None)
    if isinstance(board, str) and board:
        return board
    project_id = getattr(runtime, 'project_id', None)
    service = getattr(runtime, 'service', None)
    if project_id and service is not None:
        try:
            return service.get_project(project_id).get('board')
        except Exception:  # noqa: BLE001 — hints must never mask the real error
            return None
    return None


def _referenced_component_ids(args: Any) -> list[str]:
    """Component ids referenced anywhere inside the failing arguments."""
    ids: list[str] = []

    def walk(node: Any) -> None:
        if len(ids) >= MAX_COMPONENTS:
            return
        if isinstance(node, dict):
            component = node.get('component')
            if isinstance(component, str) and component and component not in ids:
                ids.append(component)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(args)
    return ids[:MAX_COMPONENTS]


def _component_types(runtime: Any, component_ids: list[str]) -> list[str]:
    if not component_ids:
        return []
    service = getattr(runtime, 'service', None)
    project_id = getattr(runtime, 'project_id', None)
    if service is None or not project_id:
        return []
    try:
        project = service.get_project(project_id)
    except Exception:  # noqa: BLE001
        return []
    by_id = {
        item.get('id'): item.get('type')
        for item in (project.get('components') or [])
        if isinstance(item, dict)
    }
    types = []
    for component_id in component_ids:
        kind = by_id.get(component_id)
        if isinstance(kind, str) and kind and kind not in types:
            types.append(kind)
    return types


def hardware_valid_options(name: str, args: Any, message: str, runtime: Any = None) -> dict[str, Any]:
    """Context-aware valid options for actionable hardware error messages."""
    options: dict[str, Any] = {}
    if any(marker in message for marker in PIN_HINT_MARKERS):
        types = _component_types(runtime, _referenced_component_ids(args))
        if types:
            options['component_pins'] = component_pin_options(types)
        board = _active_board(runtime)
        pins = board_pins(board)
        if pins:
            options['board_pins'] = {'board': board, 'pins': pins}
    if any(marker in message for marker in BOARD_HINT_MARKERS):
        options.update(board_options())
    return options


def invalid_arguments_payload(
    name: str,
    args: Any,
    error: Exception,
    *,
    model: type,
) -> dict[str, Any]:
    """Structured payload for tool arguments rejected by the shared schema."""
    issues = schema_issues(error)
    payload: dict[str, Any] = {
        'ok': False,
        'status': 'error',
        'error': {
            'kind': 'invalid_tool_arguments',
            'tool': name,
            'message': 'Arguments failed the shared tool schema. Fix the listed issues and call the tool again with valid values.',
            'issues': issues,
        },
        'schema': schema_summary(model),
    }
    options: dict[str, Any] = {}
    if name in BOARD_TOOLS or any(issue['path'] == 'board' for issue in issues):
        options.update(board_options())
    if options:
        payload['valid_options'] = options
    payload['recovery'] = (
        f'Call {name} again with corrected arguments; use only values consistent with '
        'schema and valid_options. Do not repeat the same failing arguments.'
    )
    return payload


def hardware_error_payload(name: str, args: Any, message: str, runtime: Any = None) -> dict[str, Any]:
    """Structured payload for hardware-rejected arguments (bad board/pin/option)."""
    payload: dict[str, Any] = {
        'ok': False,
        'status': 'error',
        'error': {
            'kind': 'invalid_hardware_argument',
            'tool': name,
            'message': message,
        },
    }
    options = hardware_valid_options(name, args, message, runtime)
    if options:
        payload['valid_options'] = options
    payload['recovery'] = (
        f'Call {name} again using one of the listed valid options; '
        'do not repeat the failed arguments unchanged.'
    )
    return payload
