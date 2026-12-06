"""Domain registry for physical-prototype / fault-injection tools."""

from __future__ import annotations

DOMAIN = 'faults'

NAMES = (
    'list_prototype_templates',
    'export_prototype_manifest',
    'list_physical_prototypes',
    'create_physical_prototype',
    'read_physical_prototype',
    'update_physical_prototype',
    'refresh_prototype_manifest',
    'suggest_prototype_mappings',
    'delete_physical_prototype',
    'run_physical_prototype',
    'complete_prototype_run',
    'list_prototype_runs',
)

DESCRIPTION = 'Plan, run and inspect physical-prototype and fault-injection scenarios.'
