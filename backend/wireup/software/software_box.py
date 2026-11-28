"""WireUp Software Box — Computer-Interface Execution, Server Supervisor & Bridge.

Mirrors the OpenCode Agent Box architecture (`backend/agent_box.py`):
- Gives OpenCode an isolated per-project Linux workspace where it can write code,
  run shell / Python / Node / SQLite / test commands (`exec_command`), start and
  supervise backend processes (`server.py`, `app.py`, `server.js`, or a custom
  `start_command`), inspect `stdout`/`stderr` logs, and test HTTP endpoints.
- When `SOFTWARE_BOX_URL` is configured (e.g. `https://wireup-software-box.onrender.com`),
  `wireup-backend` dispatches execution, process lifecycle, logs, and live HTTP
  proxy traffic to that dedicated container authenticated via `Bearer $SOFTWARE_BOX_TOKEN`.
- When `SOFTWARE_BOX_URL` is unset, it falls back seamlessly to `LocalSoftwareRunner`
  with scrubbed child environments so secrets never leak to user/agent code.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import hmac
import json
import math
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from backend.wireup.core.logging_config import get_logger
from backend.wireup.core.upstream_errors import is_cloudflare_challenge, upstream_http_error

logger = get_logger('wireup.software_box')

APP_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{1,79}$')
METRIC_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$')
SYNCABLE_CODE_RE = re.compile(
    r'^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}\.(?:html|css|js|mjs|cjs|py|sql|sh|json|svg|md|txt)$'
)
IDLE_TTL_SECONDS = 900.0
MAX_ACTIVE_PROCESSES = 10
MAX_LOG_LINES = 200
MAX_EXEC_OUTPUT_CHARS = 16_000
MAX_SYNC_FILE_BYTES = 120_000
MAX_TELEMETRY_ROWS_PER_APP = 10_000

_SECRET_ENV_PREFIXES = (
    'SOFTWARE_BOX_TOKEN',
    'JWT_SECRET',
    'WIREUP_ACCESS_TOKEN',
    'WIREUP_MCP_TOKEN',
    'DATABASE_URL',
    'OPENCODE_',
    'RELAY_',
    'REMOTE_COMPILE_TOKEN',
    'REMOTE_SIMULATION_TOKEN',
)


class SoftwareBoxError(RuntimeError):
    """Raised when a remote Software Box request fails after wake retries."""


def configured_url() -> str:
    raw = os.getenv('SOFTWARE_BOX_URL', '').strip().strip('\'"').strip().rstrip('/')
    if not raw:
        return ''
    parsed = urlsplit(raw)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        logger.warning('Ignoring malformed SOFTWARE_BOX_URL %r; falling back to local Software Box runner.', raw)
        return ''
    return raw


def configured_token() -> str:
    return os.getenv('SOFTWARE_BOX_TOKEN', '').strip().strip('\'"').strip()


def is_remote_configured() -> bool:
    return bool(configured_url())


def _remote_wake_delays() -> tuple[float, ...]:
    raw = (os.getenv('SOFTWARE_BOX_WAKE_DELAYS') or os.getenv('WIREUP_REMOTE_WAKE_DELAYS') or '').strip()
    if raw:
        parsed: list[float] = []
        for piece in raw.split(','):
            piece = piece.strip()
            if not piece:
                continue
            try:
                val = float(piece)
            except ValueError:
                continue
            if val >= 0:
                parsed.append(val)
        return tuple(parsed)
    return (1.5, 2.5, 3.5, 5.0, 5.0, 5.0, 5.0, 5.0)


def _sanitized_child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build a clean environment for user/OpenCode subprocesses without platform secrets."""
    env: dict[str, str] = {}
    for key, val in os.environ.items():
        upper = key.upper()
        if any(upper.startswith(prefix) for prefix in _SECRET_ENV_PREFIXES):
            continue
        env[key] = val
    env['PYTHONUNBUFFERED'] = '1'
    if extra:
        env.update(extra)
    return env


def _validate_app_id(app_id: str) -> str:
    cleaned = (app_id or '').strip()
    if not APP_ID_RE.match(cleaned):
        raise ValueError(f'Invalid software workspace id: {app_id!r}')
    return cleaned


def _validate_metric(metric: str | None) -> str:
    cleaned = (metric or 'temperature').strip()
    if not METRIC_RE.match(cleaned):
        return 'temperature'
    return cleaned


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return int(sock.getsockname()[1])


def _detect_python_server_mode(code: str) -> str:
    """Detect whether a Python server module exposes an ASGI `app` or runs standalone."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return 'syntax_error'

    imports_flask = 'flask' in code.lower() and 'Flask(' in code
    if imports_flask:
        return 'flask_or_script'

    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == 'app':
                    return 'asgi'
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == 'app':
                return 'asgi'
    return 'script'


def _infer_server_command(files: dict[str, str], port: int, custom_command: str | None = None) -> tuple[list[str] | None, str]:
    """Determine how to launch the user/OpenCode backend server inside the workspace."""
    if custom_command and custom_command.strip():
        # Same reason as exec_command: -l would re-read the machine profile.
        return ['sh', '-c', custom_command.strip()], 'custom'

    for py_entry in ('server.py', 'app.py'):
        if py_entry in files and files[py_entry].strip():
            module_name = py_entry[:-3]
            mode = _detect_python_server_mode(files[py_entry])
            if mode == 'syntax_error':
                return None, 'syntax_error'
            if mode == 'asgi':
                return (
                    [
                        sys.executable,
                        '-m',
                        'uvicorn',
                        f'{module_name}:app',
                        '--host',
                        '127.0.0.1',
                        '--port',
                        str(port),
                        '--log-level',
                        'info',
                    ],
                    f'python_asgi:{py_entry}',
                )
            return ([sys.executable, py_entry], f'python_script:{py_entry}')

    for js_entry in ('server.js', 'server.mjs'):
        if js_entry in files and files[js_entry].strip():
            node_bin = shutil.which('node')
            if not node_bin:
                return None, 'node_unavailable'
            return ([node_bin, js_entry], f'node:{js_entry}')

    return None, 'static_only'


class _ManagedProcess:
    def __init__(self, app_id: str, port: int, mode: str, proc: subprocess.Popen[str], signature: str):
        self.app_id = app_id
        self.port = port
        self.mode = mode
        self.proc = proc
        self.signature = signature
        self.logs: deque[str] = deque(maxlen=MAX_LOG_LINES)
        self.last_used = time.monotonic()
        self._reader_thread = threading.Thread(target=self._pump_logs, daemon=True)
        self._reader_thread.start()

    def _pump_logs(self) -> None:
        stream = self.proc.stdout
        if stream is None:
            return
        try:
            for line in stream:
                self.logs.append(line.rstrip('\r\n')[:600])
        except Exception:
            pass

    @property
    def alive(self) -> bool:
        return self.proc.poll() is None

    def stop(self) -> None:
        if self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=2.0)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass


class LocalSoftwareRunner:
    """Isolated workspace command runner, multi-runtime server supervisor & SQLite store."""

    def __init__(self, root_dir: Path | str | None = None):
        base = Path(root_dir) if root_dir else Path(tempfile.gettempdir()) / 'wireup-software-workspaces'
        self.root_dir = base
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db_lock = threading.Lock()
        self._processes: dict[str, _ManagedProcess] = {}

    def workspace_dir(self, app_id: str) -> Path:
        clean = _validate_app_id(app_id)
        directory = self.root_dir / clean
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _sync_files_to_disk(self, app_id: str, files: dict[str, str], *, prune: bool = False) -> Path:
        ws_dir = self.workspace_dir(app_id)
        expected_paths: set[Path] = set()
        for rel_path, content in files.items():
            if '..' in rel_path or rel_path.startswith('/'):
                continue
            target = (ws_dir / rel_path).resolve()
            if not str(target).startswith(str(ws_dir.resolve())):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding='utf-8')
            expected_paths.add(target)

        if prune:
            for item in ws_dir.rglob('*'):
                if (
                    item.is_file()
                    and not item.name.startswith('_wireup_')
                    and 'node_modules' not in item.parts
                    and '__pycache__' not in item.parts
                    and not item.name.endswith(('.db', '.sqlite', '.sqlite3'))
                    and item.resolve() not in expected_paths
                ):
                    item.unlink(missing_ok=True)
        return ws_dir

    def _collect_syncable_files(self, ws_dir: Path) -> dict[str, str]:
        """Read back text source files created/modified by OpenCode commands on disk."""
        collected: dict[str, str] = {}
        root_resolved = ws_dir.resolve()
        for item in sorted(ws_dir.rglob('*')):
            if not item.is_file():
                continue
            if any(part.startswith('.') or part in ('node_modules', '__pycache__', '.venv') for part in item.parts):
                continue
            if item.name.startswith('_wireup_'):
                continue
            rel = item.resolve().relative_to(root_resolved).as_posix()
            if not SYNCABLE_CODE_RE.match(rel):
                continue
            try:
                if item.stat().st_size > MAX_SYNC_FILE_BYTES:
                    continue
                text = item.read_text(encoding='utf-8')
                if '\x00' not in text:
                    collected[rel] = text
            except Exception:
                continue
            if len(collected) >= 18:
                break
        return collected

    async def exec_command(
        self,
        app_id: str,
        command: str,
        *,
        timeout_s: float = 25.0,
        files: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Execute a shell/Python/Node/SQLite/test command inside the isolated app workspace."""
        clean = _validate_app_id(app_id)
        if not isinstance(command, str) or not command.strip():
            raise ValueError('Command must be a non-empty string.')
        bounded_timeout = max(1.0, min(float(timeout_s), 60.0))

        ws_dir = self._sync_files_to_disk(clean, files, prune=False) if files is not None else self.workspace_dir(clean)
        managed_port: int | None = None
        with self._lock:
            mp = self._processes.get(clean)
            if mp and mp.alive:
                managed_port = mp.port

        env = _sanitized_child_env(
            {
                'WIREUP_APP_ID': clean,
                'WIREUP_TELEMETRY_DB': str(self._telemetry_db_path(clean)),
                **(
                    {'SERVER_PORT': str(managed_port), 'SERVER_URL': f'http://127.0.0.1:{managed_port}'}
                    if managed_port
                    else {}
                ),
            }
        )

        started = time.monotonic()

        def _run_blocking() -> tuple[int, str, str, bool]:
            # Never `sh -l`: a login shell re-reads /etc/profile, which on
            # Debian/Ubuntu contains bash-only `source`, so every command
            # printed "sh: 1: source: not found" into the user's Server logs.
            proc = subprocess.Popen(
                ['sh', '-c', command],
                cwd=str(ws_dir),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                out, err = proc.communicate(timeout=bounded_timeout)
                return int(proc.returncode or 0), out, err, False
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate()
                return 124, out or '', (err or '') + f'\n[Timed out after {bounded_timeout:.1f}s]', True

        exit_code, stdout_raw, stderr_raw, timed_out = await asyncio.to_thread(_run_blocking)
        duration_ms = round((time.monotonic() - started) * 1000, 1)
        synced_files = self._collect_syncable_files(ws_dir)

        return {
            'ok': exit_code == 0 and not timed_out,
            'app_id': clean,
            'command': command,
            'exit_code': exit_code,
            'timed_out': timed_out,
            'duration_ms': duration_ms,
            'stdout': stdout_raw[:MAX_EXEC_OUTPUT_CHARS],
            'stderr': stderr_raw[:MAX_EXEC_OUTPUT_CHARS],
            'workspace_files': synced_files,
        }

    def _telemetry_db_path(self, app_id: str) -> Path:
        return self.workspace_dir(app_id) / '_wireup_telemetry.sqlite3'

    def _ensure_telemetry_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS telemetry_points (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                metric TEXT NOT NULL,
                value REAL NOT NULL,
                unit TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT 'sensor',
                ts REAL NOT NULL
            )
            """
        )
        conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_telemetry_metric_ts ON telemetry_points(metric, ts)'
        )

    def ingest_telemetry(
        self,
        app_id: str,
        points: list[dict[str, Any]],
    ) -> dict[str, Any]:
        db_path = self._telemetry_db_path(app_id)
        now_ts = time.time()
        rows_to_insert: list[tuple[str, float, str, str, float]] = []
        for item in points[:500]:
            if not isinstance(item, dict):
                continue
            raw_val = item.get('value')
            try:
                val = float(raw_val)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            if not math.isfinite(val):
                continue
            metric = _validate_metric(str(item.get('metric') or 'temperature'))
            unit = str(item.get('unit') or ('C' if 'temp' in metric.lower() else ''))[:16]
            source = str(item.get('source') or 'live')[:24]
            raw_ts = item.get('timestamp') if item.get('timestamp') is not None else item.get('ts')
            try:
                ts = float(raw_ts) if raw_ts is not None else now_ts
                if ts > 1e12:
                    ts = ts / 1000.0
            except (TypeError, ValueError):
                ts = now_ts
            rows_to_insert.append((metric, val, unit, source, ts))

        if not rows_to_insert:
            return {'inserted': 0}

        with self._db_lock:
            with sqlite3.connect(db_path) as conn:
                self._ensure_telemetry_schema(conn)
                conn.executemany(
                    'INSERT INTO telemetry_points (metric, value, unit, source, ts) VALUES (?, ?, ?, ?, ?)',
                    rows_to_insert,
                )
                total = conn.execute('SELECT COUNT(*) FROM telemetry_points').fetchone()[0]
                if total > MAX_TELEMETRY_ROWS_PER_APP:
                    excess = total - MAX_TELEMETRY_ROWS_PER_APP
                    conn.execute(
                        'DELETE FROM telemetry_points WHERE id IN (SELECT id FROM telemetry_points ORDER BY id ASC LIMIT ?)',
                        (excess,),
                    )
                conn.commit()
        return {'inserted': len(rows_to_insert)}

    def seed_demo_telemetry(
        self,
        app_id: str,
        *,
        metric: str = 'temperature',
        unit: str = 'C',
        base: float = 24.5,
        hours: int = 24,
        minutes: int = 60,
        force: bool = False,
    ) -> dict[str, Any]:
        clean_metric = _validate_metric(metric)
        db_path = self._telemetry_db_path(app_id)
        with self._db_lock:
            with sqlite3.connect(db_path) as conn:
                self._ensure_telemetry_schema(conn)
                existing = conn.execute(
                    'SELECT COUNT(*) FROM telemetry_points WHERE metric = ?',
                    (clean_metric,),
                ).fetchone()[0]
                if existing > 0 and not force:
                    return {'seeded': False, 'existing': existing}
                if force:
                    conn.execute('DELETE FROM telemetry_points WHERE metric = ? AND source = ?', (clean_metric, 'seed'))

                now_ts = time.time()
                seed_rows: list[tuple[str, float, str, str, float]] = []
                hours_clamped = max(2, min(hours, 48))
                minutes_clamped = max(5, min(minutes, 180))

                for h in range(hours_clamped * 4, 0, -1):
                    ts = now_ts - h * 900.0
                    diurnal = 2.8 * math.sin((ts / 86400.0) * 2.0 * math.pi - 1.1)
                    ripple = 0.45 * math.cos(h * 0.7)
                    val = round(base + diurnal + ripple, 2)
                    seed_rows.append((clean_metric, val, unit, 'seed', ts))

                for m in range(minutes_clamped * 2, -1, -1):
                    ts = now_ts - m * 30.0
                    diurnal = 2.8 * math.sin((ts / 86400.0) * 2.0 * math.pi - 1.1)
                    micro = 0.65 * math.sin(m * 0.28) + 0.22 * math.cos(m * 0.9)
                    val = round(base + diurnal + micro, 2)
                    seed_rows.append((clean_metric, val, unit, 'seed', ts))

                conn.executemany(
                    'INSERT INTO telemetry_points (metric, value, unit, source, ts) VALUES (?, ?, ?, ?, ?)',
                    seed_rows,
                )
                conn.commit()
                return {'seeded': True, 'inserted': len(seed_rows)}

    def query_telemetry(
        self,
        app_id: str,
        *,
        metric: str = 'temperature',
        bucket: str = 'minute',
        limit: int = 60,
        autoseed: bool = False,
    ) -> dict[str, Any]:
        clean_metric = _validate_metric(metric)
        limit_clamped = max(1, min(int(limit), 240))
        if autoseed:
            self.seed_demo_telemetry(app_id, metric=clean_metric)

        db_path = self._telemetry_db_path(app_id)
        now_ts = time.time()
        with self._db_lock:
            with sqlite3.connect(db_path) as conn:
                self._ensure_telemetry_schema(conn)
                latest_row = conn.execute(
                    'SELECT value, unit, source, ts FROM telemetry_points WHERE metric = ? ORDER BY ts DESC LIMIT 1',
                    (clean_metric,),
                ).fetchone()

                minute_cutoff = now_ts - max(limit_clamped, 60) * 60.0
                min_rows = conn.execute(
                    """
                    SELECT CAST(ts / 60 AS INTEGER) * 60 AS bucket_ts,
                           ROUND(MIN(value), 2),
                           ROUND(AVG(value), 2),
                           ROUND(MAX(value), 2),
                           COUNT(*)
                    FROM telemetry_points
                    WHERE metric = ? AND ts >= ?
                    GROUP BY bucket_ts
                    ORDER BY bucket_ts ASC
                    LIMIT ?
                    """,
                    (clean_metric, minute_cutoff, limit_clamped),
                ).fetchall()

                hour_cutoff = now_ts - 48 * 3600.0
                hour_rows = conn.execute(
                    """
                    SELECT CAST(ts / 3600 AS INTEGER) * 3600 AS bucket_ts,
                           ROUND(MIN(value), 2),
                           ROUND(AVG(value), 2),
                           ROUND(MAX(value), 2),
                           COUNT(*)
                    FROM telemetry_points
                    WHERE metric = ? AND ts >= ?
                    GROUP BY bucket_ts
                    ORDER BY bucket_ts ASC
                    LIMIT 48
                    """,
                    (clean_metric, hour_cutoff),
                ).fetchall()

                raw_rows = conn.execute(
                    """
                    SELECT value, unit, source, ts
                    FROM telemetry_points
                    WHERE metric = ?
                    ORDER BY ts DESC
                    LIMIT ?
                    """,
                    (clean_metric, min(limit_clamped, 120)),
                ).fetchall()

        minute_series = [
            {
                'ts': int(r[0]),
                'iso': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(r[0])),
                'label': time.strftime('%H:%M', time.gmtime(r[0])),
                'min': float(r[1]),
                'avg': float(r[2]),
                'max': float(r[3]),
                'value': float(r[2]),
                'count': int(r[4]),
            }
            for r in min_rows
        ]
        hour_series = [
            {
                'ts': int(r[0]),
                'iso': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(r[0])),
                'label': time.strftime('%H:00', time.gmtime(r[0])),
                'min': float(r[1]),
                'avg': float(r[2]),
                'max': float(r[3]),
                'value': float(r[2]),
                'count': int(r[4]),
            }
            for r in hour_rows[-24:]
        ]
        raw_series = [
            {
                'value': round(float(r[0]), 2),
                'unit': r[1],
                'source': r[2],
                'ts': float(r[3]),
                'label': time.strftime('%H:%M:%S', time.gmtime(r[3])),
            }
            for r in reversed(raw_rows)
        ]

        selected = (
            hour_series if bucket == 'hour' else raw_series if bucket == 'raw' else minute_series
        )
        all_vals = [p['value'] for p in minute_series] or [p['value'] for p in raw_series]
        stats = {
            'min': round(min(all_vals), 2) if all_vals else None,
            'avg': round(sum(all_vals) / len(all_vals), 2) if all_vals else None,
            'max': round(max(all_vals), 2) if all_vals else None,
            'count': len(all_vals),
        }

        return {
            'ok': True,
            'app_id': app_id,
            'metric': clean_metric,
            'unit': latest_row[1] if latest_row else ('C' if 'temp' in clean_metric.lower() else ''),
            'bucket': bucket,
            'latest': {
                'value': round(float(latest_row[0]), 2),
                'unit': latest_row[1],
                'source': latest_row[2],
                'ts': float(latest_row[3]),
            }
            if latest_row
            else None,
            'stats': stats,
            'points': selected,
            'minute_series': minute_series,
            'hour_series': hour_series,
        }

    def _reap_idle_locked(self) -> None:
        cutoff = time.monotonic() - IDLE_TTL_SECONDS
        stale = [
            aid for aid, mp in self._processes.items()
            if not mp.alive or mp.last_used < cutoff
        ]
        for aid in stale:
            proc = self._processes.pop(aid, None)
            if proc:
                proc.stop()

    async def deploy_workspace(
        self,
        app_id: str,
        files: dict[str, str],
        *,
        start_command: str | None = None,
        force_restart: bool = False,
    ) -> dict[str, Any]:
        clean = _validate_app_id(app_id)
        ws_dir = self._sync_files_to_disk(clean, files, prune=True)

        port_probe = _pick_free_port()
        cmd, mode = _infer_server_command(files, port_probe, start_command)
        if mode == 'syntax_error':
            return {
                'ok': False,
                'app_id': clean,
                'backend_mode': 'syntax_error',
                'running': False,
                'error': 'Python backend file has a SyntaxError.',
            }
        if mode == 'node_unavailable':
            return {
                'ok': False,
                'app_id': clean,
                'backend_mode': 'node_unavailable',
                'running': False,
                'error': 'Node.js binary is not installed in this environment.',
            }
        if cmd is None:
            with self._lock:
                old = self._processes.pop(clean, None)
                if old:
                    old.stop()
            return {
                'ok': True,
                'app_id': clean,
                'backend_mode': 'static_only',
                'running': True,
            }

        signature = hashlib.sha256(
            json.dumps({'files': files, 'cmd': start_command or ''}, sort_keys=True, ensure_ascii=False).encode('utf-8')
        ).hexdigest()[:16]

        with self._lock:
            self._reap_idle_locked()
            existing = self._processes.get(clean)
            if not force_restart and existing and existing.alive and existing.signature == signature:
                existing.last_used = time.monotonic()
                return {
                    'ok': True,
                    'app_id': clean,
                    'backend_mode': existing.mode,
                    'running': True,
                    'port': existing.port,
                    'logs': list(existing.logs)[-25:],
                }
            if existing:
                existing.stop()
                self._processes.pop(clean, None)

            while len(self._processes) >= MAX_ACTIVE_PROCESSES:
                oldest_id = min(self._processes, key=lambda k: self._processes[k].last_used)
                evicted = self._processes.pop(oldest_id)
                evicted.stop()

            port = _pick_free_port()
            actual_cmd, mode = _infer_server_command(files, port, start_command)
            assert actual_cmd is not None
            env = _sanitized_child_env(
                {
                    'PORT': str(port),
                    'HOST': '127.0.0.1',
                    'WIREUP_APP_ID': clean,
                    'WIREUP_TELEMETRY_DB': str(self._telemetry_db_path(clean)),
                }
            )
            proc = subprocess.Popen(
                actual_cmd,
                cwd=str(ws_dir),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            managed = _ManagedProcess(clean, port, mode, proc, signature)
            self._processes[clean] = managed

        deadline = time.monotonic() + 5.0
        ready = False
        while time.monotonic() < deadline:
            if not managed.alive:
                break
            try:
                _reader, writer = await asyncio.open_connection('127.0.0.1', managed.port)
                writer.close()
                await writer.wait_closed()
                ready = True
                break
            except OSError:
                await asyncio.sleep(0.12)

        return {
            'ok': ready and managed.alive,
            'app_id': clean,
            'backend_mode': managed.mode,
            'running': managed.alive,
            'ready': ready,
            'port': managed.port,
            'logs': list(managed.logs)[-30:],
        }

    async def manage_server(
        self,
        app_id: str,
        action: str,
        *,
        files: dict[str, str] | None = None,
        start_command: str | None = None,
    ) -> dict[str, Any]:
        clean = _validate_app_id(app_id)
        act = (action or 'status').strip().lower()
        if act == 'stop':
            with self._lock:
                mp = self._processes.pop(clean, None)
            if mp:
                mp.stop()
            return {'ok': True, 'app_id': clean, 'action': 'stop', 'running': False}
        if act == 'logs':
            return self.get_logs(clean)
        if act == 'status':
            with self._lock:
                mp = self._processes.get(clean)
                if not mp:
                    return {'ok': True, 'app_id': clean, 'running': False, 'logs': []}
                return {
                    'ok': True,
                    'app_id': clean,
                    'running': mp.alive,
                    'backend_mode': mp.mode,
                    'port': mp.port,
                    'logs': list(mp.logs)[-30:],
                }
        if act in ('start', 'restart'):
            ws_dir = self.workspace_dir(clean)
            effective_files = files if files is not None else self._collect_syncable_files(ws_dir)
            return await self.deploy_workspace(
                clean,
                effective_files,
                start_command=start_command,
                force_restart=(act == 'restart'),
            )
        raise ValueError(f'Unsupported server action {action!r}. Use start, restart, stop, status, or logs.')

    def get_logs(self, app_id: str) -> dict[str, Any]:
        clean = _validate_app_id(app_id)
        with self._lock:
            managed = self._processes.get(clean)
            if not managed:
                return {'app_id': clean, 'running': False, 'logs': []}
            return {
                'app_id': clean,
                'running': managed.alive,
                'backend_mode': managed.mode,
                'port': managed.port,
                'logs': list(managed.logs),
            }

    async def proxy_request(
        self,
        app_id: str,
        method: str,
        subpath: str,
        *,
        query_params: dict[str, Any] | None = None,
        json_body: Any = None,
        raw_body: bytes | None = None,
        headers: dict[str, str] | None = None,
        files: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Route an app HTTP call to its live backend server (`server.py` / `server.js`) or `/api/telemetry`."""
        clean = _validate_app_id(app_id)
        norm_path = '/' + subpath.lstrip('/')
        params = dict(query_params or {})

        managed: _ManagedProcess | None = None
        with self._lock:
            managed = self._processes.get(clean)
        if (managed is None or not managed.alive) and files:
            probe_cmd, _ = _infer_server_command(files, 18000)
            if probe_cmd is not None:
                await self.deploy_workspace(clean, files)
                with self._lock:
                    managed = self._processes.get(clean)

        if managed and managed.alive:
            managed.last_used = time.monotonic()
            url = f'http://127.0.0.1:{managed.port}{norm_path}'
            try:
                async with httpx.AsyncClient(timeout=12.0) as client:
                    resp = await client.request(
                        method.upper(),
                        url,
                        params=params,
                        json=json_body if raw_body is None and json_body is not None else None,
                        content=raw_body,
                        headers=headers,
                    )
                if resp.status_code != 404 or not norm_path.startswith('/api/telemetry'):
                    content_type = resp.headers.get('content-type', 'application/json')
                    parsed_json = None
                    if 'application/json' in content_type:
                        try:
                            parsed_json = resp.json()
                        except Exception:
                            parsed_json = None
                    return {
                        'status_code': resp.status_code,
                        'content_type': content_type,
                        'json': parsed_json,
                        'text': resp.text if parsed_json is None else None,
                    }
            except Exception as exc:
                logger.warning('Software process proxy error for %s %s: %s', clean, norm_path, exc)

        if norm_path.rstrip('/') in ('/api/telemetry', '/telemetry'):
            if method.upper() == 'POST':
                payload = json_body
                if payload is None and raw_body:
                    try:
                        payload = json.loads(raw_body.decode('utf-8'))
                    except Exception:
                        payload = {}
                if isinstance(payload, dict) and payload.get('seed'):
                    res = self.seed_demo_telemetry(
                        clean,
                        metric=str(payload.get('metric') or 'temperature'),
                        unit=str(payload.get('unit') or 'C'),
                        base=float(payload.get('base') or 24.5),
                        force=bool(payload.get('force', False)),
                    )
                    return {'status_code': 200, 'content_type': 'application/json', 'json': res}
                points = (
                    payload.get('points')
                    if isinstance(payload, dict) and isinstance(payload.get('points'), list)
                    else [payload]
                    if isinstance(payload, dict)
                    else []
                )
                res = self.ingest_telemetry(clean, points)
                return {'status_code': 200, 'content_type': 'application/json', 'json': res}

            if method.upper() == 'GET':
                res = self.query_telemetry(
                    clean,
                    metric=str(params.get('metric') or 'temperature'),
                    bucket=str(params.get('bucket') or params.get('granularity') or 'minute'),
                    limit=int(params.get('limit') or 60),
                    autoseed=str(params.get('autoseed', '0')).lower() in ('1', 'true', 'yes'),
                )
                return {'status_code': 200, 'content_type': 'application/json', 'json': res}

        return {
            'status_code': 404,
            'content_type': 'application/json',
            'json': {'detail': f'No software route matched {norm_path}.'},
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            self._reap_idle_locked()
            running = [aid for aid, mp in self._processes.items() if mp.alive]
        return {
            'ok': True,
            'mode': 'local',
            'running_apps': len(running),
            'apps': running,
        }

    def shutdown(self) -> None:
        with self._lock:
            for mp in self._processes.values():
                mp.stop()
            self._processes.clear()


local_runner = LocalSoftwareRunner()


class SoftwareBoxBridge:
    """Unified client that uses remote `SOFTWARE_BOX_URL` when configured, else `local_runner`."""

    def _headers(self) -> dict[str, str]:
        token = configured_token()
        return {'Authorization': f'Bearer {token}'} if token else {}

    async def _remote_request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: dict[str, Any] | None = None,
        timeout: float = 35.0,
        wake_on_cold_start: bool = True,
    ) -> dict[str, Any]:
        base = configured_url()
        delays = _remote_wake_delays() if wake_on_cold_start else ()
        total_attempts = len(delays) + 1
        last_exc: Exception | None = None

        for attempt in range(total_attempts):
            try:
                headers = {'accept': 'application/json', 'user-agent': 'WireUp-Software-Bridge/1.0', **self._headers()}
                async with httpx.AsyncClient(base_url=base, timeout=timeout, trust_env=False) as client:
                    resp = await client.request(method, path, json=json_body, params=params, headers=headers)
                if resp.status_code in (502, 503, 504) and attempt < len(delays):
                    await asyncio.sleep(delays[attempt])
                    continue
                if resp.status_code >= 400:
                    if is_cloudflare_challenge(resp.status_code, resp.headers, resp.content) or resp.status_code == 429:
                        detail = upstream_http_error('Software runner', resp.status_code, resp.headers, resp.content)
                    else:
                        detail = resp.text[:300]
                    raise SoftwareBoxError(f'Software Box HTTP {resp.status_code}: {detail}')
                data = resp.json()
                return data if isinstance(data, dict) else {'result': data}
            except (httpx.HTTPError, ValueError) as exc:
                last_exc = exc
                if isinstance(exc, httpx.HTTPError) and attempt < len(delays):
                    await asyncio.sleep(delays[attempt])
                    continue
                raise SoftwareBoxError(f'Software Box unreachable ({exc})') from exc
        raise SoftwareBoxError(f'Software Box request failed ({last_exc or "exhausted retries"}).')

    async def status(self) -> dict[str, Any]:
        if is_remote_configured():
            try:
                remote = await self._remote_request('GET', '/health', timeout=8.0, wake_on_cold_start=False)
                return {**remote, 'configured': True, 'mode': 'remote', 'origin': configured_url()}
            except Exception as exc:
                return {'ok': False, 'configured': True, 'mode': 'remote', 'origin': configured_url(), 'error': str(exc)}
        return {**local_runner.status(), 'configured': False}

    async def deploy(
        self,
        app_id: str,
        files: dict[str, str],
        *,
        start_command: str | None = None,
        force_restart: bool = False,
    ) -> dict[str, Any]:
        if is_remote_configured():
            return await self._remote_request(
                'PUT',
                f'/apps/{_validate_app_id(app_id)}/deploy',
                json_body={'files': files, 'start_command': start_command, 'force_restart': force_restart},
            )
        return await local_runner.deploy_workspace(
            app_id, files, start_command=start_command, force_restart=force_restart,
        )

    async def exec_command(
        self,
        app_id: str,
        command: str,
        *,
        timeout_s: float = 25.0,
        files: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if is_remote_configured():
            return await self._remote_request(
                'POST',
                f'/apps/{_validate_app_id(app_id)}/exec',
                json_body={'command': command, 'timeout_s': timeout_s, 'files': files},
                timeout=max(35.0, timeout_s + 10.0),
            )
        return await local_runner.exec_command(app_id, command, timeout_s=timeout_s, files=files)

    async def manage_server(
        self,
        app_id: str,
        action: str,
        *,
        files: dict[str, str] | None = None,
        start_command: str | None = None,
    ) -> dict[str, Any]:
        if is_remote_configured():
            return await self._remote_request(
                'POST',
                f'/apps/{_validate_app_id(app_id)}/server',
                json_body={'action': action, 'files': files, 'start_command': start_command},
            )
        return await local_runner.manage_server(
            app_id, action, files=files, start_command=start_command,
        )

    async def logs(self, app_id: str) -> dict[str, Any]:
        clean = _validate_app_id(app_id)
        if is_remote_configured():
            try:
                return await self._remote_request(
                    'GET',
                    f'/apps/{clean}/logs',
                    timeout=8.0,
                    wake_on_cold_start=False,
                )
            except Exception as exc:
                logger.warning('Software Box logs unavailable for %s (%s); returning empty log view.', clean, exc)
                return {
                    'app_id': clean,
                    'running': False,
                    'backend_mode': 'remote-unavailable',
                    'logs': [],
                    'warning': str(exc),
                }
        return local_runner.get_logs(clean)

    async def ingest_telemetry(self, app_id: str, points: list[dict[str, Any]]) -> dict[str, Any]:
        if is_remote_configured():
            return await self._remote_request('POST', f'/apps/{_validate_app_id(app_id)}/telemetry', json_body={'points': points})
        return local_runner.ingest_telemetry(app_id, points)

    async def query_telemetry(
        self,
        app_id: str,
        *,
        metric: str = 'temperature',
        bucket: str = 'minute',
        limit: int = 60,
        autoseed: bool = False,
    ) -> dict[str, Any]:
        clean = _validate_app_id(app_id)
        if is_remote_configured():
            try:
                return await self._remote_request(
                    'GET',
                    f'/apps/{clean}/telemetry',
                    params={'metric': metric, 'bucket': bucket, 'limit': limit, 'autoseed': int(autoseed)},
                    timeout=12.0,
                    wake_on_cold_start=False,
                )
            except Exception as exc:
                logger.warning('Software Box telemetry read fallback for %s: %s', clean, exc)
                return local_runner.query_telemetry(clean, metric=metric, bucket=bucket, limit=limit, autoseed=autoseed)
        return local_runner.query_telemetry(clean, metric=metric, bucket=bucket, limit=limit, autoseed=autoseed)

    async def proxy(
        self,
        app_id: str,
        method: str,
        subpath: str,
        *,
        query_params: dict[str, Any] | None = None,
        json_body: Any = None,
        raw_body: bytes | None = None,
        files: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        clean = _validate_app_id(app_id)
        if is_remote_configured():
            body_obj = json_body
            if body_obj is None and raw_body:
                try:
                    body_obj = json.loads(raw_body.decode('utf-8'))
                except Exception:
                    body_obj = None
            try:
                return await self._remote_request(
                    'POST',
                    f'/apps/{clean}/proxy',
                    json_body={
                        'method': method.upper(),
                        'path': subpath,
                        'params': query_params or {},
                        'json': body_obj,
                        'files': files,
                    },
                )
            except Exception as exc:
                logger.warning('Software Box remote proxy error for %s %s: %s', clean, subpath, exc)
                return {
                    'status_code': 502,
                    'content_type': 'application/json',
                    'json': {'error': str(exc)},
                    'text': None,
                }
        return await local_runner.proxy_request(
            clean,
            method,
            subpath,
            query_params=query_params,
            json_body=json_body,
            raw_body=raw_body,
            files=files,
        )


software_box = SoftwareBoxBridge()


def verify_box_bearer(auth_header: str | None) -> bool:
    expected = configured_token()
    if not expected:
        return True
    if not auth_header or not auth_header.lower().startswith('bearer '):
        return False
    supplied = auth_header.split(' ', 1)[1].strip()
    return hmac.compare_digest(supplied.encode('utf-8'), expected.encode('utf-8'))
