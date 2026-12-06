"""Domain registry for base / project + catalog tools.

These are the always-on tools every WireUp workspace needs: session/health
status, project selection, and the component/library catalog search that the
agent calls before any mutation.
"""

from __future__ import annotations

DOMAIN = 'base'

# Native (non-schema) tools live here alongside the schema-backed catalog tools.
NAMES = (
    'status',
    'list_projects',
    'create_project',
    'select_project',
    'read_project',
    'search_components',
    'search_example_requirements',
    'get_example_reference',
    'get_task_status',
    'cancel_task',
)

DESCRIPTION = 'Project, session and catalog search tools available in every workspace.'
