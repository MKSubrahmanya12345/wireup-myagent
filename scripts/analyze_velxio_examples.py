"""Static analysis of the Velxio examples export.

``analyze()`` walks ``backend/templates/velxio-examples.json`` and produces one
report record per example: what the example requires (parts, wiring, pins,
firmware, dependencies, instructions), what the canonical WireUp service can do
with it today (static checks only), and why it is blocked when it is blocked.

This is the script behind ``backend/templates/example-analysis.json``. The
report is deliberately honest about what it does NOT prove:
``verification.real_compile`` and ``verification.browser_run`` are always
``not_verified`` — static analysis never compiled a sketch nor opened a
browser. Run the samples in the app and compile them for real before claiming
they work.

Usage: ``python3 scripts/analyze_velxio_examples.py`` (prints the report as
JSON), or import and ``asyncio.run(analyze())``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.wireup.hardware.hardware import BOARD_CONFIG  # noqa: E402
from backend.wireup.projects.sample_projects import (  # noqa: E402
    CORE_HEADERS,
    EXAMPLES_PATH,
    STARTER_IDS,
    example_boards,
    example_source,
    external_headers,
    normalize_template,
)
from backend.wireup.projects.first_party_examples import IDS as FIRST_PARTY_IDS  # noqa: E402
from backend.wireup.hardware.hardware import service  # noqa: E402

SCHEMA_VERSION = 2
METHOD = ('Static analysis of the exported examples against the canonical service '
          'catalog and board runtimes. Nothing here compiled, ran, or verified a sketch.')
MAX_LIST_ITEMS = 64
MAX_SOURCE_CHARS = 2000


def _bound_list(items: list) -> list:
    return list(items[:MAX_LIST_ITEMS])


def _source_entries(example: dict) -> list[tuple[str, str]]:
    files = example.get('files') or []
    if files:
        return [(f"files[{index}].content", entry.get('content', ''))
                for index, entry in enumerate(files)]
    boards = example.get('boards') or []
    if any('code' in board for board in boards):
        return [(f"boards[{index}].code", board.get('code', ''))
                for index, board in enumerate(boards) if 'code' in board]
    return [('code', example.get('code', ''))]


def _referenced_pins(example: dict, catalog) -> list[str]:
    """Every 'component:pin' the wires reference, as far as they resolve."""
    pins: list[str] = []
    by_id = {}
    for part in example.get('components', []):
        by_id[part.get('id')] = part.get('type')
    for wire in example.get('wires', []):
        for side in ('start', 'end'):
            endpoint = wire.get(side) or {}
            kind = by_id.get(endpoint.get('componentId'), endpoint.get('componentId'))
            pin = endpoint.get('pin')
            if kind and pin:
                pins.append(f'{kind}:{pin}')
    return _bound_list(sorted(set(pins)))


def _requirements(example: dict, catalog) -> dict:
    entries = _source_entries(example)
    combined = '\n'.join(content for _, content in entries)
    parts = example.get('components', [])
    wires = example.get('wires', [])
    return {
        'purpose': (example.get('description') or '').strip()[:300],
        'parts': {
            'count': len(parts),
            'types': _bound_list(sorted({part.get('type', '') for part in parts})),
        },
        'wiring': {
            'count': len(wires),
            'format': 'componentId+pin endpoints',
        },
        'pins': _referenced_pins(example, catalog),
        'firmware': {
            'language': example.get('languageMode', 'arduino'),
            'source_count': len(entries),
            'chars': len(combined),
            'preview': combined[:MAX_SOURCE_CHARS],
        },
        'dependencies': {
            'declared_libraries': _bound_list(sorted(set(example.get('libraries') or []))),
            'external_headers': _bound_list(external_headers(combined)),
            'core_headers_only': not (example.get('libraries') or external_headers(combined)),
        },
        'instructions': {
            'description_chars': len(example.get('description') or ''),
            'category': example.get('category'),
            'difficulty': example.get('difficulty'),
        },
        'boards': _bound_list(example_boards(example, catalog)),
    }


def _blockers(example: dict, catalog) -> tuple[list[dict], str | None]:
    """Static blockers, mirroring example_capabilities but standalone."""
    blockers: list[dict] = []
    language = example.get('languageMode', 'arduino')
    if language != 'arduino':
        blockers.append({'category': 'unsupported_language', 'detail': language})
    files = example.get('files') or []
    if len(files) > 1:
        blockers.append({'category': 'multi_file', 'detail': [f.get('name') for f in files]})
    boards = example_boards(example, catalog)
    unsupported = [board for board in boards if board not in BOARD_CONFIG]
    if len(boards) > 1 or len(example.get('boards') or []) > 1:
        blockers.append({'category': 'multi_board', 'detail': boards})
    if unsupported:
        blockers.append({'category': 'unsupported_board', 'detail': unsupported})
    normalized = None
    try:
        normalized = normalize_template(example, catalog, library_free=False)
    except (ValueError, KeyError, TypeError) as error:
        blockers.append({'category': 'canonical_validation_gap', 'detail': str(error)[:500]})
    except Exception as error:  # catalog misses surface as HTTPException/ValueError
        detail = getattr(error, 'detail', None) or str(error)
        blockers.append({'category': 'canonical_validation_gap', 'detail': str(detail)[:500]})
    if normalized:
        board = normalized['board']
        if BOARD_CONFIG[board]['simulation'] != 'browser':
            blockers.append({'category': 'runtime_unavailable', 'detail': board})
    dependencies = {
        'declared_libraries': sorted(set(example.get('libraries') or [])),
        'include_headers': sorted(set(re.findall(
            r'^\s*#\s*include\s*[<"]([^>"\n]+)', '\n'.join(c for _, c in _source_entries(example)),
            re.MULTILINE))),
    }
    if dependencies['declared_libraries'] or any(
            header not in CORE_HEADERS for header in dependencies['include_headers']):
        blockers.append({'category': 'dependency_unverified', 'detail': dependencies})
    return blockers, normalized


def _classification(example_id: str, blockers: list[dict]) -> str:
    if example_id in STARTER_IDS and example_id not in set(FIRST_PARTY_IDS):
        return 'selected_starter'
    if blockers:
        return 'blocked'
    return 'canonical_candidate_unverified'


async def analyze() -> dict:
    """Produce the full static-analysis report over the examples export."""
    await asyncio.sleep(0)  # an async entry point so callers can stay cooperative
    catalog = service.catalog
    raw = json.loads(EXAMPLES_PATH.read_text(encoding='utf-8'))
    examples = []
    classification: Counter[str] = Counter()
    language: Counter[str] = Counter()
    blocker_categories: Counter[str] = Counter()
    for example in raw:
        requirements = _requirements(example, catalog)
        blockers, normalized = _blockers(example, catalog)
        klass = _classification(example['id'], blockers)
        classification[klass] += 1
        language[example.get('languageMode', 'arduino')] += 1
        for blocker in blockers:
            blocker_categories[blocker['category']] += 1
        examples.append({
            'id': example['id'],
            'title': example.get('title', ''),
            'category': example.get('category'),
            'difficulty': example.get('difficulty'),
            'boards': requirements['boards'],
            'language': example.get('languageMode', 'arduino'),
            'requirements': requirements,
            'dependencies': requirements['dependencies'],
            'blockers': blockers,
            'classification': klass,
            'selected': example['id'] in STARTER_IDS,
            'canonical_supported': normalized is not None,
            'canonical_validation': 'passed' if normalized is not None else 'failed',
            'verification': {
                'canonical_service': 'passed' if normalized is not None else 'failed',
                'real_compile': 'not_verified',
                'browser_run': 'not_verified',
                'electrical_safety': 'not_verified',
            },
            'provenance': {
                'source': 'backend/templates/velxio-examples.json',
                'source_modified': False,
            },
        })
    return {
        'schema_version': SCHEMA_VERSION,
        'method': METHOD,
        'source': 'backend/templates/velxio-examples.json',
        'source_sha256': hashlib.sha256(EXAMPLES_PATH.read_bytes()).hexdigest(),
        'total': len(examples),
        'counts': {
            'classification': dict(sorted(classification.items())),
            'language': dict(sorted(language.items())),
            'blocker_categories': dict(sorted(blocker_categories.items())),
        },
        'examples': examples,
    }


def main() -> None:
    print(json.dumps(asyncio.run(analyze()), indent=2, default=str))


if __name__ == '__main__':
    main()
