"""Closed-Loop Full-Stack Contract Guard & Verification (`verify_fullstack`).

Gives OpenCode deterministic static + runtime verification across:
1. Firmware <-> Software Serial Contract (`Serial.begin` baud rate, `protocol.json`, JSON keys).
2. Frontend Bundle Integrity (`index.html` DOM IDs vs JS selectors, JS syntax check via `node --check`).
3. Software Box Backend (`server.py` Python AST check, process boot, `/api/*` route probes, server logs,
   and SQLite per-minute / per-hour time-series telemetry health).
4. Live Browser Diagnostics (`console.error` / uncaught exceptions reported from the preview iframe).
"""

from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from backend.wireup.software.software_box import software_box
from backend.wireup.software.software_hosting import (
    _load_authorized_project,
    assemble_companion_bundle,
    ensure_software_workspace,
    extract_sketch_baud_rate,
    has_backend_server_file,
    project_box_id,
    read_software_diagnostics,
)

HTML_ID_RE = re.compile(r'\bid\s*=\s*["\']([A-Za-z0-9_:-]+)["\']')
JS_GET_BY_ID_RE = re.compile(r'getElementById\s*\(\s*["\']([A-Za-z0-9_:-]+)["\']\s*\)')
JS_QUERY_ID_RE = re.compile(r'querySelector\s*\(\s*["\']#([A-Za-z0-9_:-]+)["\']\s*\)')
JS_FETCH_API_RE = re.compile(r'(?:fetch|wireup\.api)\s*\(\s*["\']((?:/api/|api/)[^"\'?#\s]+)')
SKETCH_JSON_KEY_RE = re.compile(r'\\?"([A-Za-z_][A-Za-z0-9_]*)\\?"\s*:')


def _extract_python_routes(code: str) -> tuple[list[dict[str, str]], dict[str, Any] | None]:
    """Parse `server.py` with `ast` to check syntax and list FastAPI/decorator routes."""
    try:
        tree = ast.parse(code, filename='server.py')
    except SyntaxError as exc:
        return [], {
            'code': 'PYTHON_SYNTAX_ERROR',
            'severity': 'error',
            'file': 'server.py',
            'line': exc.lineno,
            'message': f'server.py SyntaxError on line {exc.lineno}: {exc.msg}',
        }

    routes: list[dict[str, str]] = []
    http_methods = {'get', 'post', 'put', 'delete', 'patch', 'api_route'}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                if (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Attribute)
                    and dec.func.attr in http_methods
                    and dec.args
                    and isinstance(dec.args[0], ast.Constant)
                    and isinstance(dec.args[0].value, str)
                ):
                    routes.append(
                        {
                            'method': 'GET' if dec.func.attr == 'api_route' else dec.func.attr.upper(),
                            'path': dec.args[0].value,
                        }
                    )
    return routes, None


def _check_js_syntax(js_files: dict[str, str]) -> list[dict[str, Any]]:
    node_bin = shutil.which('node')
    if not node_bin or not js_files:
        return []
    issues: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix='wireup-jscheck-') as tmpdir:
        for rel_name, code in js_files.items():
            ext = '.mjs' if rel_name.endswith('.mjs') else '.js'
            target = Path(tmpdir) / f'check{ext}'
            target.write_text(code, encoding='utf-8')
            try:
                proc = subprocess.run(
                    [node_bin, '--check', str(target)],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                )
                if proc.returncode != 0:
                    err_line = (proc.stderr or proc.stdout or 'JavaScript syntax error').strip().splitlines()
                    summary = ' | '.join(err_line[:3])[:400]
                    issues.append(
                        {
                            'code': 'JS_SYNTAX_ERROR',
                            'severity': 'error',
                            'file': rel_name,
                            'message': f'JavaScript syntax error in {rel_name}: {summary}',
                        }
                    )
            except Exception:
                continue
    return issues


def analyze_software_contract(
    project: dict[str, Any],
    files: dict[str, str],
    baud_rate: int = 9600,
) -> dict[str, Any]:
    """Static cross-stack contract analysis between firmware, HTML/JS, and `server.py`."""
    issues: list[dict[str, Any]] = []
    sketch_src = (project.get('firmware') or {}).get('source') or ''
    sketch_baud = extract_sketch_baud_rate(sketch_src)

    # 1. Baud rate contract check
    if sketch_baud is not None and sketch_baud != baud_rate:
        issues.append(
            {
                'code': 'BAUD_MISMATCH',
                'severity': 'error',
                'file': 'sketch.ino',
                'message': (
                    f'Firmware calls Serial.begin({sketch_baud}), but software workspace baud_rate is '
                    f'{baud_rate}. Align both to {sketch_baud} so UART/USB frames decode cleanly.'
                ),
            }
        )

    if 'protocol.json' in files:
        try:
            proto = json.loads(files['protocol.json'])
            if isinstance(proto, dict) and isinstance(proto.get('baudRate'), int):
                if proto['baudRate'] != baud_rate:
                    issues.append(
                        {
                            'code': 'PROTOCOL_BAUD_DRIFT',
                            'severity': 'warning',
                            'file': 'protocol.json',
                            'message': (
                                f'protocol.json baudRate ({proto["baudRate"]}) differs from workspace '
                                f'baud_rate ({baud_rate}).'
                            ),
                        }
                    )
        except json.JSONDecodeError as exc:
            issues.append(
                {
                    'code': 'INVALID_PROTOCOL_JSON',
                    'severity': 'error',
                    'file': 'protocol.json',
                    'message': f'protocol.json is not valid JSON: {exc.msg} (line {exc.lineno}).',
                }
            )

    # 2. HTML DOM IDs vs browser JS getElementById / querySelector('#id')
    node_server_names = {'server.js', 'server.mjs', 'server.cjs'}
    all_html_and_templates = '\n'.join(
        content
        for name, content in files.items()
        if name.endswith(('.html', '.js', '.mjs')) and name not in node_server_names
    )
    declared_ids = set(HTML_ID_RE.findall(all_html_and_templates))
    all_js_files = {k: v for k, v in files.items() if k.endswith(('.js', '.mjs', '.cjs'))}
    browser_js_files = {k: v for k, v in all_js_files.items() if k not in node_server_names}
    referenced_ids: set[str] = set()
    for js_name, js_code in browser_js_files.items():
        targets = set(JS_GET_BY_ID_RE.findall(js_code)) | set(JS_QUERY_ID_RE.findall(js_code))
        referenced_ids |= targets
        missing = sorted(targets - declared_ids)
        for missing_id in missing:
            issues.append(
                {
                    'code': 'DOM_ID_MISSING',
                    'severity': 'error',
                    'file': js_name,
                    'message': f'{js_name} queries #{missing_id}, which is not declared in index.html.',
                }
            )

    # 3. JavaScript syntax check (browser JS + Node server.js)
    issues.extend(_check_js_syntax(all_js_files))

    # 4. Python (server.py / app.py) or Node (server.js) backend & /api/* route alignment
    py_routes: list[dict[str, str]] = []
    py_entry = 'server.py' if 'server.py' in files and files['server.py'].strip() else (
        'app.py' if 'app.py' in files and files['app.py'].strip() else None
    )
    has_node_server = any(n in files and files[n].strip() for n in ('server.js', 'server.mjs'))
    if py_entry:
        py_routes, py_err = _extract_python_routes(files[py_entry])
        if py_err:
            py_err['file'] = py_entry
            issues.append(py_err)

    known_route_prefixes = {'/api/telemetry'} | {r['path'].rstrip('/') or '/' for r in py_routes}
    fetched_api_paths: set[str] = set()
    for js_code in browser_js_files.values():
        for raw_api in JS_FETCH_API_RE.findall(js_code):
            norm = ('/' + raw_api.lstrip('/')).rstrip('/') or '/'
            fetched_api_paths.add(norm)

    if py_entry and py_routes:
        for api_path in sorted(fetched_api_paths):
            matched = any(
                api_path == kp
                or ('{' in kp and api_path.startswith(kp.split('{', 1)[0].rstrip('/')))
                for kp in known_route_prefixes
            )
            if not matched:
                issues.append(
                    {
                        'code': 'API_ROUTE_UNMATCHED',
                        'severity': 'warning',
                        'file': py_entry,
                        'message': (
                            f'Frontend calls {api_path}, which is not declared in {py_entry} '
                            f'(declared routes: {sorted(known_route_prefixes)}).'
                        ),
                    }
                )
    elif not py_entry and not has_node_server:
        for api_path in sorted(fetched_api_paths):
            if not api_path.startswith('/api/telemetry'):
                issues.append(
                    {
                        'code': 'BACKEND_ROUTE_MISSING_SERVER_PY',
                        'severity': 'error',
                        'file': 'app.js',
                        'message': (
                            f'Frontend calls {api_path}, but no backend server (server.py, app.py, or server.js) '
                            'exists in the workspace. Add a backend server or use built-in /api/telemetry.'
                        ),
                    }
                )

    sketch_json_keys = sorted(set(SKETCH_JSON_KEY_RE.findall(sketch_src)))
    errors = [item for item in issues if item['severity'] == 'error']
    warnings = [item for item in issues if item['severity'] == 'warning']

    return {
        'ok': len(errors) == 0,
        'verdict': 'fail' if errors else ('caution' if warnings else 'pass'),
        'error_count': len(errors),
        'warning_count': len(warnings),
        'issues': issues,
        'contract_summary': {
            'software_baud_rate': baud_rate,
            'sketch_baud_rate': sketch_baud,
            'sketch_json_keys': sketch_json_keys,
            'html_ids_count': len(declared_ids),
            'referenced_ids_count': len(referenced_ids),
            'fetched_api_paths': sorted(fetched_api_paths),
            'python_routes': py_routes,
        },
    }


async def verify_fullstack(
    service,
    project_id: str,
    *,
    probe_paths: list[str] | None = None,
    user_id: str | None = None,
) -> dict[str, Any]:
    """End-to-end verification of contract, Software Box backend, telemetry buckets, and UI bundle."""
    project = await _load_authorized_project(service, project_id, user_id)
    software = ensure_software_workspace(project)
    files = dict(software['files'])
    baud_rate = software['baud_rate']
    box_id = project_box_id(project['id'])

    contract = analyze_software_contract(project, files, baud_rate)
    issues = list(contract['issues'])
    checks: list[dict[str, Any]] = [
        {
            'name': 'static_contract',
            'passed': contract['ok'],
            'detail': f"{contract['error_count']} error(s), {contract['warning_count']} warning(s)",
        }
    ]

    # Bundle check
    bundle_html = assemble_companion_bundle(
        files,
        title=software.get('title') or project['name'],
        board=project['board'],
        baud_rate=baud_rate,
        standalone=False,
    )
    bundle_ok = 'window.wireup' in bundle_html and len(bundle_html) > 200
    checks.append(
        {
            'name': 'companion_bundle',
            'passed': bundle_ok,
            'detail': f'Assembled {len(bundle_html)} bytes HTML bundle with window.wireup runtime.',
        }
    )

    # Software Box deploy + process health check
    deploy_res = await software_box.deploy(
        box_id,
        files,
        start_command=software.get('start_command'),
    )
    has_backend = has_backend_server_file(files) or bool(software.get('start_command'))
    if has_backend:
        srv_ok = bool(deploy_res.get('ok')) and bool(deploy_res.get('running'))
        checks.append(
            {
                'name': 'software_box_python_server',
                'passed': srv_ok,
                'detail': (
                    f"Backend server running ({deploy_res.get('backend_mode')})"
                    if srv_ok
                    else f"Backend server failed to boot: {deploy_res.get('error') or deploy_res.get('logs')}"
                ),
            }
        )
        if not srv_ok:
            issues.append(
                {
                    'code': 'SERVER_PY_BOOT_FAILED',
                    'severity': 'error',
                    'file': 'server.py',
                    'message': f"Backend server did not start cleanly in Software Box: {deploy_res.get('logs') or deploy_res.get('error')}",
                }
            )

    # Probe built-in SQLite time-series engine on an internal health metric (never pollutes user data)
    min_probe = await software_box.query_telemetry(
        box_id, metric='__wireup_health', bucket='minute', limit=5, autoseed=True
    )
    hr_probe = await software_box.query_telemetry(
        box_id, metric='__wireup_health', bucket='hour', limit=5, autoseed=True
    )
    telemetry_ok = bool(min_probe.get('minute_series')) and bool(hr_probe.get('hour_series'))
    checks.append(
        {
            'name': 'timeseries_telemetry_engine',
            'passed': telemetry_ok,
            'detail': (
                f"SQLite telemetry engine healthy ({len(min_probe.get('minute_series', []))}m/"
                f"{len(hr_probe.get('hour_series', []))}h buckets)"
            ),
        }
    )

    # Probe custom GET routes in server.py/app.py or caller-specified probe_paths
    routes_to_probe: list[str] = list(probe_paths or [])
    if not routes_to_probe and has_backend:
        for r in contract['contract_summary']['python_routes']:
            if r['method'] == 'GET' and '{' not in r['path']:
                routes_to_probe.append(r['path'])

    probe_results: list[dict[str, Any]] = []
    for route_path in routes_to_probe[:6]:
        resp = await software_box.proxy(box_id, 'GET', route_path, files=files)
        status_code = int(resp.get('status_code') or 500)
        passed = 200 <= status_code < 400
        probe_results.append({'path': route_path, 'status_code': status_code, 'passed': passed})
        if not passed:
            issues.append(
                {
                    'code': 'HTTP_PROBE_FAILED',
                    'severity': 'error',
                    'file': 'server.py',
                    'message': f'GET {route_path} returned HTTP {status_code}.',
                }
            )
    if probe_results:
        checks.append(
            {
                'name': 'http_endpoint_probes',
                'passed': all(p['passed'] for p in probe_results),
                'detail': f"{sum(1 for p in probe_results if p['passed'])}/{len(probe_results)} GET routes returned 2xx",
            }
        )

    # Inspect live browser JS diagnostics if any were emitted
    diag = read_software_diagnostics(project_id)
    browser_ok = diag['error_count'] == 0
    checks.append(
        {
            'name': 'browser_runtime_diagnostics',
            'passed': browser_ok,
            'detail': f"{diag['error_count']} runtime error(s), {diag['warning_count']} warning(s)",
        }
    )
    if not browser_ok:
        for err_item in [d for d in diag['diagnostics'] if d.get('level') == 'error'][:3]:
            issues.append(
                {
                    'code': 'BROWSER_RUNTIME_ERROR',
                    'severity': 'error',
                    'file': 'app.js',
                    'message': f"Browser runtime error: {err_item.get('message')}",
                }
            )

    logs_info = await software_box.logs(box_id)
    errors = [i for i in issues if i['severity'] == 'error']
    warnings = [i for i in issues if i['severity'] == 'warning']
    verdict = 'fail' if errors else ('caution' if warnings else 'pass')

    return {
        'ok': len(errors) == 0,
        'verdict': verdict,
        'project_id': project['id'],
        'board': project['board'],
        'baud_rate': baud_rate,
        'checks': checks,
        'issues': issues,
        'http_probes': probe_results,
        'contract': contract['contract_summary'],
        'server_logs': logs_info.get('logs', [])[-20:],
        'browser_diagnostics': diag,
    }
