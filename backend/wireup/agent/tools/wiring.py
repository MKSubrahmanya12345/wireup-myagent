"""Domain registry for wiring / circuit-editing tools."""

from __future__ import annotations

DOMAIN = 'wiring'

NAMES = (
    'add_component',
    'set_board',
    'remove_component',
    'modify_component',
    'connect_wire',
    'remove_wire',
    'wire_circuit',
    'validate_circuit',
    'analyze_preflight',
    'generate_bom',
)

DESCRIPTION = 'Place components, wire the circuit, run DRC/power-rail checks and produce a BOM.'
