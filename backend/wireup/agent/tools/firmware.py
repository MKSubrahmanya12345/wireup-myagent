"""Domain registry for firmware authoring, library and compile tools."""

from __future__ import annotations

DOMAIN = 'firmware'

NAMES = (
    'generate_firmware',
    'read_firmware',
    'edit_firmware',
    'compile_firmware',
    'read_compiler_errors',
    'search_libraries',
    'list_libraries',
    'install_library',
    'uninstall_library',
    'set_project_libraries',
)

DESCRIPTION = 'Author firmware, manage Arduino libraries and compile the project binary.'
