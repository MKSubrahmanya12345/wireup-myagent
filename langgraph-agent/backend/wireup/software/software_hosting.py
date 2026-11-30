"""WireUp Software Workspace, Software Box Bridge, Bundler & Live Hosted Apps.

Provides:
1. Bounded multi-file companion software storage per hardware project
   (`index.html`, `styles.css`, `app.js`, `protocol.json`, optional Python
   `server.py`, plus helper modules).
2. Dual-Mode `window.wireup` HTML bundler:
   - Embedded Sandboxed Mode (`standalone=False`): bridges UART/WebSerial lines,
     console/error diagnostics, `window.wireup.telemetry` (per-minute & per-hour
     SQLite time-series buckets), and relative `fetch('/api/...')` calls via
     `postMessage` through the `/studio/:projectId` or `/apps/:slug` host frame
     into the WireUp Software Box (`SOFTWARE_BOX_URL` or local runner fallback).
   - Standalone Deployable Mode (`standalone=True`): embeds a native browser
     `navigator.serial` WebSerial driver + client-side in-memory per-minute and
     per-hour bucket aggregator so exported apps run standalone on Vercel,
     Netlify, GitHub Pages, or Docker.
3. Live Hosted Apps store (`HostedApp` PostgreSQL table + JSON mirror under
   `<data_dir>/_hosted_apps/<slug>.json`) and FastAPI routes under
   `/api/software/*` and `/api/hosted-apps/*`.
"""

from __future__ import annotations

import copy
import html
import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from backend.wireup.hardware.hardware import BOARD_CONFIG, fail, identifier, now
from backend.wireup.accounts.hardware_auth import get_current_user_optional
from backend.wireup.core.logging_config import get_logger
from backend.wireup.software.software_box import software_box

logger = get_logger('wireup.software')

ALLOWED_BAUD_RATES = (9600, 19200, 38400, 57600, 115200)
MAX_SOFTWARE_FILES = 18
MAX_FILE_BYTES = 120_000
MAX_WORKSPACE_BYTES = 300_000
MAX_DIAGNOSTICS = 80

FILE_PATH_RE = re.compile(
    r'^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}\.(?:html|css|js|mjs|cjs|py|sql|sh|json|svg|md|txt)$'
)
SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9-]{2,62}$')
BACKEND_ENTRY_FILES = ('server.py', 'app.py', 'server.js', 'server.mjs')


def has_backend_server_file(files: dict[str, str]) -> bool:
    return any(entry in files and bool(str(files[entry]).strip()) for entry in BACKEND_ENTRY_FILES)

_DIAGNOSTICS_LOCK = threading.Lock()
_PROJECT_DIAGNOSTICS: dict[str, list[dict[str, Any]]] = {}


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def project_box_id(project_id: str) -> str:
    return f'proj-{project_id}'


def hosted_box_id(slug: str) -> str:
    return f'app-{slug}'


def validate_software_path(path: str) -> str:
    if not isinstance(path, str):
        fail(400, 'Software file path must be a string.')
    cleaned = path.strip()
    if cleaned.startswith('./'):
        cleaned = cleaned[2:]
    if (
        not cleaned
        or '..' in cleaned
        or '//' in cleaned
        or cleaned.startswith('/')
        or '\\' in cleaned
        or not FILE_PATH_RE.match(cleaned)
    ):
        fail(
            400,
            'Invalid software file path. Use clean relative filenames ending in '
            '.html, .css, .js, .mjs, .cjs, .py, .sql, .sh, .json, .svg, .md, or .txt.',
        )
    return cleaned


def validate_baud_rate(baud_rate: int | None) -> int:
    if baud_rate is None:
        return 9600
    if type(baud_rate) is not int or baud_rate not in ALLOWED_BAUD_RATES:
        fail(400, f'Unsupported baud_rate. Allowed values: {", ".join(map(str, ALLOWED_BAUD_RATES))}.')
    return baud_rate


def normalize_slug(raw: str) -> str:
    slug = re.sub(r'[^a-z0-9]+', '-', raw.lower()).strip('-')
    slug = re.sub(r'-{2,}', '-', slug)[:54].strip('-')
    if len(slug) < 3:
        slug = (slug + '-app').strip('-')
    if not slug or not slug[0].isalnum():
        slug = 'wireup-' + slug
    return slug[:62]


def extract_sketch_baud_rate(sketch_source: str | None) -> int | None:
    """Detect `Serial.begin(<baud>)` in Arduino firmware source."""
    if not sketch_source:
        return None
    cleaned = re.sub(r'//[^\n]*', '', sketch_source)
    cleaned = re.sub(r'/\*.*?\*/', '', cleaned, flags=re.DOTALL)
    match = re.search(r'\bSerial\.begin\s*\(\s*(\d+)\s*\)', cleaned)
    if not match:
        return None
    try:
        val = int(match.group(1))
        return val if val in ALLOWED_BAUD_RATES else val
    except ValueError:
        return None


def default_software_files(project_name: str = 'Hardware App', board: str = 'arduino-uno') -> dict[str, str]:
    safe_title = html.escape((project_name or 'Hardware App').strip()[:80])
    hardware_project = board != 'unselected' and board in BOARD_CONFIG
    board_label = html.escape(BOARD_CONFIG.get(board, {}).get('name', board))
    subtitle = (
        f'Target board: <strong id="board-name">{board_label}</strong>'
        if hardware_project
        else 'Pure software project — no board required'
    )
    return {
        'index.html': f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_title}</title>
  <link rel="stylesheet" href="styles.css" />
</head>
<body>
  <main class="shell">
    <header class="topbar">
      <div>
        <span class="eyebrow">WireUp Live Companion</span>
        <h1 id="app-title">{safe_title}</h1>
        <p class="subtitle">{subtitle}</p>
      </div>
      <div class="conn-group">
        <span id="conn-badge" class="badge badge-idle">Waiting for link</span>
        <button id="usb-btn" type="button" class="btn-secondary">Connect USB</button>
      </div>
    </header>

    <section class="cards" id="telemetry-cards">
      <article class="card">
        <span class="card-label">Link Mode</span>
        <strong class="card-value" id="metric-mode">Standby</strong>
      </article>
      <article class="card">
        <span class="card-label">Messages RX</span>
        <strong class="card-value" id="metric-rx">0</strong>
      </article>
      <article class="card">
        <span class="card-label">Latest Reading</span>
        <strong class="card-value" id="metric-latest">—</strong>
      </article>
    </section>

    <section class="panel">
      <div class="panel-head">
        <h2>Command Deck</h2>
        <div class="quick-actions">
          <button type="button" class="chip" data-cmd="PING">PING</button>
          <button type="button" class="chip" data-cmd="STATUS">STATUS</button>
          <button type="button" class="chip" data-cmd="TOGGLE">TOGGLE</button>
        </div>
      </div>
      <form id="cmd-form" class="cmd-row">
        <input id="cmd-input" type="text" placeholder="Send serial command (e.g. LED:ON or JSON)..." autocomplete="off" />
        <button type="submit" class="btn-primary">Send</button>
      </form>
    </section>

    <section class="panel">
      <div class="panel-head">
        <h2>Live Serial Stream</h2>
        <button id="clear-btn" type="button" class="btn-ghost">Clear</button>
      </div>
      <pre id="serial-log" class="serial-log">Waiting for serial output from simulator or physical USB board...</pre>
    </section>
  </main>
  <script src="app.js"></script>
</body>
</html>
""",
        'styles.css': """:root {
  color-scheme: dark;
  --bg: #0b0d12;
  --panel: #121621;
  --border: rgba(255, 255, 255, 0.09);
  --text: #f3f5f9;
  --muted: #8b93a7;
  --accent: #38bdf8;
  --ok: #34d399;
}

* {
  box-sizing: border-box;
}

body {
  margin: 0;
  font-family: Inter, ui-sans-serif, system-ui, -apple-system, sans-serif;
  background: radial-gradient(circle at top right, rgba(56, 189, 248, 0.08), transparent 45%), var(--bg);
  color: var(--text);
  min-height: 100vh;
}

.shell {
  max-width: 900px;
  margin: 0 auto;
  padding: 24px 20px 40px;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.topbar {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 14px;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--border);
}

.eyebrow {
  font-size: 11px;
  letter-spacing: 0.12em;
  text-transform: uppercase;
  color: var(--accent);
  font-weight: 600;
}

h1 {
  margin: 4px 0;
  font-size: 22px;
  font-weight: 650;
}

.subtitle {
  margin: 0;
  font-size: 13px;
  color: var(--muted);
}

.conn-group {
  display: flex;
  align-items: center;
  gap: 10px;
}

.badge {
  font-size: 12px;
  padding: 5px 10px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: rgba(255, 255, 255, 0.04);
}

.badge-live {
  border-color: rgba(52, 211, 153, 0.35);
  background: rgba(52, 211, 153, 0.12);
  color: var(--ok);
}

.cards {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 12px;
}

.card, .panel {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 14px 16px;
}

.card-label {
  display: block;
  font-size: 11px;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--muted);
}

.card-value {
  display: block;
  margin-top: 6px;
  font-size: 20px;
  font-weight: 650;
  font-variant-numeric: tabular-nums;
}

.panel-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  margin-bottom: 12px;
}

h2 {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
}

.quick-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

button {
  cursor: pointer;
  font: inherit;
}

.btn-primary {
  background: var(--accent);
  color: #04131d;
  border: none;
  border-radius: 8px;
  padding: 9px 16px;
  font-size: 13px;
  font-weight: 600;
}

.btn-secondary, .chip, .btn-ghost {
  background: rgba(255, 255, 255, 0.05);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 7px 12px;
  font-size: 12px;
}

.chip:hover, .btn-secondary:hover {
  border-color: rgba(56, 189, 248, 0.45);
}

.cmd-row {
  display: flex;
  gap: 8px;
}

.cmd-row input {
  flex: 1;
  background: rgba(0, 0, 0, 0.3);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 9px 12px;
  color: var(--text);
  font-size: 13px;
}

.serial-log {
  margin: 0;
  background: rgba(0, 0, 0, 0.38);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px;
  height: 210px;
  overflow-y: auto;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  line-height: 1.5;
  white-space: pre-wrap;
}
""",
        'app.js': """const badge = document.getElementById('conn-badge');
const usbBtn = document.getElementById('usb-btn');
const metricMode = document.getElementById('metric-mode');
const metricRx = document.getElementById('metric-rx');
const metricLatest = document.getElementById('metric-latest');
const serialLog = document.getElementById('serial-log');
const cmdForm = document.getElementById('cmd-form');
const cmdInput = document.getElementById('cmd-input');
const clearBtn = document.getElementById('clear-btn');

let rxCount = 0;
let started = false;

function appendLog(prefix, text) {
  if (!started) {
    serialLog.textContent = '';
    started = true;
  }
  const stamp = new Date().toLocaleTimeString();
  serialLog.textContent += `[${stamp}] ${prefix} ${text}\\n`;
  serialLog.scrollTop = serialLog.scrollHeight;
}

window.wireup.onStatus((status) => {
  const live = Boolean(status.connected);
  badge.textContent = live
    ? `${status.mode === 'usb' ? 'USB Hardware' : 'Simulator UART'} · ${status.baudRate} baud`
    : 'Disconnected';
  badge.className = live ? 'badge badge-live' : 'badge';
  metricMode.textContent = live ? (status.mode === 'usb' ? 'Physical USB' : 'Simulated MCU (virtual)') : 'Standby';
  // Virtual-first: a live simulator already streams UART both ways, so the
  // connect button only matters for physical hardware or a detached state.
  if (status.mode === 'usb' && live) {
    usbBtn.textContent = 'Disconnect USB';
    usbBtn.disabled = false;
  } else if (live) {
    usbBtn.textContent = 'Simulator attached';
    usbBtn.disabled = true;
  } else {
    usbBtn.textContent = 'Connect';
    usbBtn.disabled = false;
  }
});

window.wireup.onLine((line) => {
  rxCount += 1;
  metricRx.textContent = String(rxCount);
  metricLatest.textContent = line.slice(0, 28);
  appendLog('RX', line);
});

window.wireup.onJson((payload) => {
  const entries = Object.entries(payload || {});
  if (entries.length > 0) {
    const [k, v] = entries[0];
    metricLatest.textContent = `${k}: ${v}`;
  }
});

usbBtn.addEventListener('click', async () => {
  const current = window.wireup.getStatus();
  if (current.connected && current.mode === 'usb') {
    await window.wireup.disconnectUsb();
  } else {
    await window.wireup.connectUsb();
  }
});

cmdForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  const cmd = cmdInput.value.trim();
  if (!cmd) return;
  await window.wireup.send(cmd);
  appendLog('TX', cmd);
  cmdInput.value = '';
});

document.querySelectorAll('[data-cmd]').forEach((btn) => {
  btn.addEventListener('click', async () => {
    const cmd = btn.getAttribute('data-cmd');
    if (!cmd) return;
    await window.wireup.send(cmd);
    appendLog('TX', cmd);
  });
});

clearBtn.addEventListener('click', () => {
  serialLog.textContent = '';
  started = true;
});
""",
        'protocol.json': json.dumps(
            {
                'baudRate': 9600,
                'lineEnding': '\n',
                'commands': ['PING', 'STATUS', 'TOGGLE'],
                'telemetryFormat': 'newline-delimited text or JSON lines',
            },
            indent=2,
        )
        + '\n',
    }


def ensure_software_workspace(project: dict[str, Any], *, enable: bool = False) -> dict[str, Any]:
    software = project.get('software')
    sketch_baud = extract_sketch_baud_rate((project.get('firmware') or {}).get('source'))
    default_baud = sketch_baud if sketch_baud in ALLOWED_BAUD_RATES else 9600
    already_enabled = bool(
        enable
        or (isinstance(software, dict) and software.get('enabled'))
        or (isinstance(software, dict) and software.get('hosted_slug'))
    )
    if not isinstance(software, dict) or not isinstance(software.get('files'), dict) or not software['files']:
        software = {
            'enabled': already_enabled,
            'title': project.get('name') or 'Hardware App',
            'description': '',
            'baud_rate': default_baud,
            'files': default_software_files(project.get('name') or 'Hardware App', project.get('board') or 'arduino-uno'),
            'hosted_slug': software.get('hosted_slug') if isinstance(software, dict) else None,
            'updated_at': now(),
        }
        project['software'] = software
        return software
    software['enabled'] = already_enabled
    software.setdefault('title', project.get('name') or 'Hardware App')
    software.setdefault('description', '')
    software['baud_rate'] = validate_baud_rate(software.get('baud_rate', default_baud))
    software.setdefault('hosted_slug', None)
    software.setdefault('updated_at', project.get('updated_at') or now())
    return software


def _safe_inline_script(code: str) -> str:
    return code.replace('</script', '<\\/script')


def _safe_inline_style(css: str) -> str:
    return css.replace('</style', '<\\/style')


def _runtime_sdk_script(meta: dict[str, Any], protocol_obj: Any, standalone: bool) -> str:
    meta_json = _safe_inline_script(json.dumps(meta, ensure_ascii=False))
    proto_json = _safe_inline_script(json.dumps(protocol_obj, ensure_ascii=False))

    if not standalone:
        return f"""<script>
(function () {{
  const META = {meta_json};
  window.WIREUP_META = META;
  window.WIREUP_PROTOCOL = {proto_json};

  let status = {{
    connected: false,
    mode: 'disconnected',
    baudRate: META.baudRate || 9600,
    board: META.board || 'arduino-uno',
    portLabel: null
  }};

  const lineListeners = new Set();
  const jsonListeners = new Set();
  const statusListeners = new Set();
  const pendingUsb = new Map();
  const pendingHttp = new Map();
  let reqSeq = 1;

  function postToHost(payload) {{
    try {{
      if (window.parent && window.parent !== window) {{
        window.parent.postMessage(Object.assign({{ source: 'wireup-companion' }}, payload), '*');
      }}
    }} catch (_err) {{}}
  }}

  function reportDiag(level, message, stack) {{
    postToHost({{
      type: 'diagnostic',
      level: level,
      message: String(message || '').slice(0, 600),
      stack: stack ? String(stack).slice(0, 1000) : undefined,
      timestamp: new Date().toISOString()
    }});
  }}

  ['error', 'warn'].forEach(function (level) {{
    const orig = console[level];
    console[level] = function () {{
      try {{
        const msg = Array.from(arguments).map(function (item) {{
          if (item instanceof Error) return item.message;
          return typeof item === 'object' ? JSON.stringify(item) : String(item);
        }}).join(' ');
        reportDiag(level, msg);
      }} catch (_e) {{}}
      return orig.apply(console, arguments);
    }};
  }});

  window.addEventListener('error', function (ev) {{
    reportDiag('error', ev.message || 'Uncaught script error', ev.error && ev.error.stack);
  }});
  window.addEventListener('unhandledrejection', function (ev) {{
    const reason = ev.reason;
    reportDiag('error', 'Unhandled rejection: ' + (reason && reason.message ? reason.message : String(reason)), reason && reason.stack);
  }});

  function proxyFetch(path, init) {{
    const opts = init || {{}};
    const method = String(opts.method || 'GET').toUpperCase();
    let bodyText = null;
    if (opts.body !== undefined && opts.body !== null) {{
      bodyText = typeof opts.body === 'string' ? opts.body : JSON.stringify(opts.body);
    }}
    const requestId = 'http-' + (reqSeq++);
    return new Promise(function (resolve, reject) {{
      pendingHttp.set(requestId, {{ resolve: resolve, reject: reject }});
      postToHost({{
        type: 'http_proxy',
        requestId: requestId,
        method: method,
        path: path.startsWith('/') ? path : '/' + path,
        body: bodyText
      }});
      setTimeout(function () {{
        if (pendingHttp.has(requestId)) {{
          pendingHttp.delete(requestId);
          reject(new Error('Software Box request timed out: ' + path));
        }}
      }}, 20000);
    }});
  }}

  // Transparently bridge relative /api/* fetches inside sandboxed srcDoc iframes
  const nativeFetch = window.fetch ? window.fetch.bind(window) : null;
  if (nativeFetch) {{
    window.fetch = function (input, init) {{
      if (typeof input === 'string' && (input.startsWith('/api/') || input.startsWith('api/'))) {{
        return proxyFetch(input, init);
      }}
      return nativeFetch(input, init);
    }};
  }}

  function autoIngestParsedTelemetry(parsed) {{
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return;
    const points = [];
    Object.keys(parsed).forEach(function (key) {{
      const val = Number(parsed[key]);
      if (Number.isFinite(val)) {{
        const kLower = key.toLowerCase();
        const metric = (kLower === 'temp' || kLower === 'temp_c' || kLower === 'tempc') ? 'temperature' : kLower;
        points.push({{ metric: metric, value: val, source: status.mode || 'serial' }});
      }}
    }});
    if (points.length > 0) {{
      proxyFetch('/api/telemetry', {{
        method: 'POST',
        body: JSON.stringify({{ points: points }})
      }}).catch(function () {{}});
    }}
  }}

  function emitLine(rawLine) {{
    const line = String(rawLine || '').replace(/\\r$/, '');
    lineListeners.forEach(function (fn) {{
      try {{ fn(line); }} catch (err) {{ reportDiag('error', err && err.message ? err.message : err, err && err.stack); }}
    }});
    const trimmed = line.trim();
    if ((trimmed.startsWith('{{') && trimmed.endsWith('}}')) || (trimmed.startsWith('[') && trimmed.endsWith(']'))) {{
      try {{
        const parsed = JSON.parse(trimmed);
        autoIngestParsedTelemetry(parsed);
        jsonListeners.forEach(function (fn) {{
          try {{ fn(parsed, line); }} catch (err) {{ reportDiag('error', err && err.message ? err.message : err, err && err.stack); }}
        }});
        return;
      }} catch (_parseErr) {{}}
    }}
    // Also detect plain numeric or "Temp: 24.6" lines for effortless live graphing
    const kvMatch = trimmed.match(/^(?:temp|temperature)\\s*[:=]\\s*(-?\\d+(?:\\.\\d+)?)/i);
    if (kvMatch) {{
      autoIngestParsedTelemetry({{ temperature: parseFloat(kvMatch[1]) }});
    }}
  }}

  function emitStatus(next) {{
    status = Object.assign({{}}, status, next || {{}});
    statusListeners.forEach(function (fn) {{
      try {{ fn(Object.assign({{}}, status)); }} catch (err) {{ reportDiag('error', err && err.message ? err.message : err); }}
    }});
  }}

  window.addEventListener('message', function (event) {{
    const msg = event && event.data;
    if (!msg || msg.source !== 'wireup-host') return;
    if (msg.type === 'serial_line') {{
      emitLine(msg.line);
    }} else if (msg.type === 'serial_chunk' && typeof msg.data === 'string') {{
      msg.data.split(/\\r?\\n/).filter(Boolean).forEach(emitLine);
    }} else if (msg.type === 'status') {{
      emitStatus(msg.status || {{}});
    }} else if (msg.type === 'usb_result' && msg.requestId && pendingUsb.has(msg.requestId)) {{
      const entry = pendingUsb.get(msg.requestId);
      pendingUsb.delete(msg.requestId);
      if (msg.ok === false) entry.reject(new Error(msg.error || 'USB request failed'));
      else {{
        // Reflect the resolved link (physical USB or the virtual simulator
        // UART) so onStatus listeners update badges/buttons immediately.
        const resolved = msg.status || status;
        emitStatus(resolved);
        entry.resolve(resolved);
      }}
    }} else if (msg.type === 'http_proxy_result' && msg.requestId && pendingHttp.has(msg.requestId)) {{
      const entry = pendingHttp.get(msg.requestId);
      pendingHttp.delete(msg.requestId);
      if (msg.error) {{
        entry.reject(new Error(msg.error));
      }} else {{
        const bodyStr = typeof msg.body === 'string' ? msg.body : JSON.stringify(msg.body ?? {{}});
        const resp = new Response(bodyStr, {{
          status: msg.status || 200,
          headers: {{ 'Content-Type': msg.contentType || 'application/json' }}
        }});
        entry.resolve(resp);
      }}
    }}
  }});

  window.wireup = {{
    meta: META,
    protocol: window.WIREUP_PROTOCOL,
    getStatus: function () {{ return Object.assign({{}}, status); }},
    api: function (path, init) {{ return proxyFetch(path, init); }},
    telemetry: {{
      record: async function (metricOrPoint, value, unit) {{
        const point = typeof metricOrPoint === 'object' && metricOrPoint !== null
          ? metricOrPoint
          : {{ metric: String(metricOrPoint || 'temperature'), value: Number(value), unit: unit || '' }};
        const resp = await proxyFetch('/api/telemetry', {{
          method: 'POST',
          body: JSON.stringify({{ points: [point] }})
        }});
        return resp.json();
      }},
      series: async function (options) {{
        const opts = options || {{}};
        const q = new URLSearchParams({{
          metric: String(opts.metric || 'temperature'),
          bucket: String(opts.bucket || 'minute'),
          limit: String(opts.limit || 60),
          autoseed: opts.autoseed === true ? '1' : '0'
        }});
        const resp = await proxyFetch('/api/telemetry?' + q.toString(), {{ method: 'GET' }});
        return resp.json();
      }},
      seed: async function (options) {{
        const opts = Object.assign({{ seed: true, metric: 'temperature', unit: 'C', base: 24.5 }}, options || {{}});
        const resp = await proxyFetch('/api/telemetry', {{
          method: 'POST',
          body: JSON.stringify(opts)
        }});
        return resp.json();
      }}
    }},
    send: async function (payload) {{
      let text = '';
      if (typeof payload === 'string') {{
        text = payload.endsWith('\\n') || payload.endsWith('\\r') ? payload : payload + '\\n';
      }} else {{
        text = JSON.stringify(payload) + '\\n';
      }}
      postToHost({{ type: 'serial_tx', data: text }});
      return true;
    }},
    sendRaw: async function (rawText) {{
      postToHost({{ type: 'serial_tx', data: String(rawText ?? '') }});
      return true;
    }},
    onLine: function (fn) {{
      if (typeof fn !== 'function') return function () {{}};
      lineListeners.add(fn);
      return function () {{ lineListeners.delete(fn); }};
    }},
    onJson: function (fn) {{
      if (typeof fn !== 'function') return function () {{}};
      jsonListeners.add(fn);
      return function () {{ jsonListeners.delete(fn); }};
    }},
    onStatus: function (fn) {{
      if (typeof fn !== 'function') return function () {{}};
      statusListeners.add(fn);
      try {{ fn(Object.assign({{}}, status)); }} catch (_e) {{}}
      return function () {{ statusListeners.delete(fn); }};
    }},
    connectUsb: function (options) {{
      const requestId = 'usb-' + (reqSeq++);
      return new Promise(function (resolve, reject) {{
        pendingUsb.set(requestId, {{ resolve: resolve, reject: reject }});
        postToHost({{
          type: 'request_usb_connect',
          requestId: requestId,
          baudRate: (options && options.baudRate) || status.baudRate || META.baudRate || 9600
        }});
        setTimeout(function () {{
          if (pendingUsb.has(requestId)) {{
            pendingUsb.delete(requestId);
            resolve(Object.assign({{}}, status));
          }}
        }}, 30000);
      }});
    }},
    disconnectUsb: function () {{
      const requestId = 'usb-' + (reqSeq++);
      return new Promise(function (resolve, reject) {{
        pendingUsb.set(requestId, {{ resolve: resolve, reject: reject }});
        postToHost({{ type: 'request_usb_disconnect', requestId: requestId }});
        setTimeout(function () {{
          if (pendingUsb.has(requestId)) {{
            pendingUsb.delete(requestId);
            resolve(Object.assign({{}}, status));
          }}
        }}, 5000);
      }});
    }}
  }};

  window.addEventListener('DOMContentLoaded', function () {{
    postToHost({{ type: 'ready', baudRate: META.baudRate || 9600 }});
  }});
}})();
</script>"""

    # Standalone self-contained WebSerial + client-side telemetry store for exported static apps
    return f"""<script>
(function () {{
  const META = {meta_json};
  window.WIREUP_META = META;
  window.WIREUP_PROTOCOL = {proto_json};

  let port = null;
  let reader = null;
  let writer = null;
  let keepReading = false;
  let status = {{
    connected: false,
    mode: 'disconnected',
    baudRate: META.baudRate || 9600,
    board: META.board || 'arduino-uno',
    portLabel: null
  }};

  const lineListeners = new Set();
  const jsonListeners = new Set();
  const statusListeners = new Set();
  const localPoints = [];

  function seedLocal(metric, base) {{
    if (localPoints.some(function (p) {{ return p.metric === metric; }})) return;
    const nowSec = Date.now() / 1000;
    for (let h = 96; h > 0; h--) {{
      const ts = nowSec - h * 900;
      const val = +(base + 2.6 * Math.sin((ts / 86400) * Math.PI * 2 - 1.1)).toFixed(2);
      localPoints.push({{ metric: metric, value: val, unit: 'C', ts: ts }});
    }}
    for (let m = 120; m >= 0; m--) {{
      const ts = nowSec - m * 30;
      const val = +(base + 2.6 * Math.sin((ts / 86400) * Math.PI * 2 - 1.1) + 0.5 * Math.sin(m * 0.3)).toFixed(2);
      localPoints.push({{ metric: metric, value: val, unit: 'C', ts: ts }});
    }}
  }}

  function aggregateBuckets(metric, windowSec, maxBuckets) {{
    const filtered = localPoints.filter(function (p) {{ return p.metric === metric; }});
    const map = new Map();
    filtered.forEach(function (p) {{
      const b = Math.floor(p.ts / windowSec) * windowSec;
      if (!map.has(b)) map.set(b, []);
      map.get(b).push(p.value);
    }});
    return Array.from(map.entries()).sort(function (a, b) {{ return a[0] - b[0]; }}).slice(-maxBuckets).map(function (entry) {{
      const ts = entry[0];
      const vals = entry[1];
      const avg = +(vals.reduce(function (s, v) {{ return s + v; }}, 0) / vals.length).toFixed(2);
      const d = new Date(ts * 1000);
      const hh = String(d.getHours()).padStart(2, '0');
      const mm = String(d.getMinutes()).padStart(2, '0');
      return {{
        ts: ts,
        label: windowSec >= 3600 ? hh + ':00' : hh + ':' + mm,
        min: +Math.min.apply(null, vals).toFixed(2),
        avg: avg,
        max: +Math.max.apply(null, vals).toFixed(2),
        value: avg,
        count: vals.length
      }};
    }});
  }}

  function emitStatus(next) {{
    status = Object.assign({{}}, status, next || {{}});
    statusListeners.forEach(function (fn) {{
      try {{ fn(Object.assign({{}}, status)); }} catch (_e) {{}}
    }});
  }}

  function emitLine(rawLine) {{
    const line = String(rawLine || '').replace(/\\r$/, '');
    lineListeners.forEach(function (fn) {{ try {{ fn(line); }} catch (_e) {{}} }});
    const trimmed = line.trim();
    if ((trimmed.startsWith('{{') && trimmed.endsWith('}}')) || (trimmed.startsWith('[') && trimmed.endsWith(']'))) {{
      try {{
        const parsed = JSON.parse(trimmed);
        Object.keys(parsed || {{}}).forEach(function (k) {{
          const v = Number(parsed[k]);
          if (Number.isFinite(v)) localPoints.push({{ metric: k === 'temp' ? 'temperature' : k, value: v, unit: 'C', ts: Date.now() / 1000 }});
        }});
        jsonListeners.forEach(function (fn) {{ try {{ fn(parsed, line); }} catch (_e) {{}} }});
      }} catch (_err) {{}}
    }}
  }}

  async function readLoop() {{
    const decoder = new TextDecoder();
    let buffer = '';
    while (port && port.readable && keepReading) {{
      reader = port.readable.getReader();
      try {{
        while (keepReading) {{
          const res = await reader.read();
          if (res.done) break;
          if (res.value) {{
            buffer += decoder.decode(res.value, {{ stream: true }});
            const parts = buffer.split(/\\n/);
            buffer = parts.pop() || '';
            parts.forEach(emitLine);
          }}
        }}
      }} catch (_err) {{
        break;
      }} finally {{
        try {{ reader.releaseLock(); }} catch (_e) {{}}
        reader = null;
      }}
    }}
  }}

  async function connectUsb(options) {{
    if (!('serial' in navigator)) {{
      throw new Error('WebSerial requires Chrome, Edge, or Opera over HTTPS or localhost.');
    }}
    const baudRate = (options && options.baudRate) || status.baudRate || META.baudRate || 9600;
    if (port) await disconnectUsb();
    port = await navigator.serial.requestPort();
    await port.open({{ baudRate: baudRate }});
    writer = port.writable ? port.writable.getWriter() : null;
    keepReading = true;
    emitStatus({{ connected: true, mode: 'usb', baudRate: baudRate, portLabel: 'USB Serial' }});
    readLoop();
    return Object.assign({{}}, status);
  }}

  async function disconnectUsb() {{
    keepReading = false;
    try {{ if (reader) await reader.cancel(); }} catch (_e) {{}}
    try {{ if (writer) writer.releaseLock(); }} catch (_e) {{}}
    writer = null;
    try {{ if (port) await port.close(); }} catch (_e) {{}}
    port = null;
    emitStatus({{ connected: false, mode: 'disconnected', portLabel: null }});
    return Object.assign({{}}, status);
  }}

  async function writeText(text) {{
    if (!writer) throw new Error('Connect a USB board first.');
    await writer.write(new TextEncoder().encode(text));
    return true;
  }}

  window.wireup = {{
    meta: META,
    protocol: window.WIREUP_PROTOCOL,
    getStatus: function () {{ return Object.assign({{}}, status); }},
    telemetry: {{
      record: async function (metricOrPoint, value, unit) {{
        const p = typeof metricOrPoint === 'object' ? metricOrPoint : {{ metric: metricOrPoint || 'temperature', value: Number(value), unit: unit || 'C' }};
        localPoints.push({{ metric: p.metric || 'temperature', value: Number(p.value), unit: p.unit || 'C', ts: Date.now() / 1000 }});
        return {{ inserted: 1 }};
      }},
      series: async function (options) {{
        const opts = options || {{}};
        const metric = opts.metric || 'temperature';
        if (opts.autoseed !== false) seedLocal(metric, 24.5);
        const minuteSeries = aggregateBuckets(metric, 60, opts.limit || 60);
        const hourSeries = aggregateBuckets(metric, 3600, 24);
        const latest = localPoints.filter(function (p) {{ return p.metric === metric; }}).slice(-1)[0] || null;
        return {{
          ok: true,
          metric: metric,
          bucket: opts.bucket || 'minute',
          latest: latest,
          minute_series: minuteSeries,
          hour_series: hourSeries,
          points: opts.bucket === 'hour' ? hourSeries : minuteSeries
        }};
      }},
      seed: async function (options) {{
        const opts = options || {{}};
        seedLocal(opts.metric || 'temperature', opts.base || 24.5);
        return {{ seeded: true }};
      }}
    }},
    send: function (payload) {{
      const text = typeof payload === 'string'
        ? (payload.endsWith('\\n') || payload.endsWith('\\r') ? payload : payload + '\\n')
        : (JSON.stringify(payload) + '\\n');
      return writeText(text);
    }},
    sendRaw: function (rawText) {{ return writeText(String(rawText ?? '')); }},
    onLine: function (fn) {{ lineListeners.add(fn); return function () {{ lineListeners.delete(fn); }}; }},
    onJson: function (fn) {{ jsonListeners.add(fn); return function () {{ jsonListeners.delete(fn); }}; }},
    onStatus: function (fn) {{
      statusListeners.add(fn);
      try {{ fn(Object.assign({{}}, status)); }} catch (_e) {{}}
      return function () {{ statusListeners.delete(fn); }};
    }},
    connectUsb: connectUsb,
    disconnectUsb: disconnectUsb
  }};
}})();
</script>"""


def assemble_companion_bundle(
    files: dict[str, str],
    *,
    title: str = 'Hardware App',
    board: str = 'arduino-uno',
    baud_rate: int = 9600,
    standalone: bool = False,
) -> str:
    """Compile software workspace files into a single runnable HTML document."""
    html_doc = files.get('index.html')
    if not html_doc:
        html_doc = default_software_files(title, board)['index.html']

    protocol_obj: Any = {}
    if 'protocol.json' in files:
        try:
            protocol_obj = json.loads(files['protocol.json'])
        except Exception:
            protocol_obj = {'raw': files['protocol.json'][:2000]}

    css_names = sorted(
        [name for name in files if name.endswith('.css')],
        key=lambda n: (0 if n == 'styles.css' else 1, n),
    )
    js_names = sorted(
        [
            name
            for name in files
            if (name.endswith('.js') or name.endswith('.mjs'))
            and name not in ('server.js', 'server.mjs', 'server.cjs')
        ],
        key=lambda n: (1 if n == 'app.js' else 0, n),
    )

    bundled_html = html_doc
    for css_name in css_names:
        pattern = re.compile(
            r'<link\b[^>]*href=["\'](?:\./)?' + re.escape(css_name) + r'["\'][^>]*>',
            re.IGNORECASE,
        )
        bundled_html = pattern.sub('', bundled_html)

    for js_name in js_names:
        pattern = re.compile(
            r'<script\b[^>]*src=["\'](?:\./)?' + re.escape(js_name) + r'["\'][^>]*>\s*</script>',
            re.IGNORECASE,
        )
        bundled_html = pattern.sub('', bundled_html)

    style_block = '\n'.join(
        f'<style data-wireup-file="{html.escape(name)}">\n{_safe_inline_style(files[name])}\n</style>'
        for name in css_names
    )
    sdk_block = _runtime_sdk_script(
        {'title': title, 'board': board, 'baudRate': baud_rate, 'standalone': standalone},
        protocol_obj,
        standalone=standalone,
    )
    script_block = '\n'.join(
        f'<script data-wireup-file="{html.escape(name)}">\n{_safe_inline_script(files[name])}\n</script>'
        for name in js_names
    )

    head_injection = f'{style_block}\n{sdk_block}'
    if re.search(r'</head>', bundled_html, re.IGNORECASE):
        bundled_html = re.sub(
            r'</head>',
            lambda _m: f'{head_injection}\n</head>',
            bundled_html,
            count=1,
            flags=re.IGNORECASE,
        )
    else:
        bundled_html = f'{head_injection}\n{bundled_html}'

    if script_block:
        if re.search(r'</body>', bundled_html, re.IGNORECASE):
            bundled_html = re.sub(
                r'</body>',
                lambda _m: f'{script_block}\n</body>',
                bundled_html,
                count=1,
                flags=re.IGNORECASE,
            )
        else:
            bundled_html = f'{bundled_html}\n{script_block}'

    return bundled_html


def _latest_project_hex(project: dict[str, Any]) -> str | None:
    artifacts = project.get('_artifacts')
    if not isinstance(artifacts, dict) or not artifacts:
        return None
    fw_rev = (project.get('firmware') or {}).get('revision')
    candidates = list(artifacts.values())
    for item in reversed(candidates):
        if (
            isinstance(item, dict)
            and item.get('format') == 'hex'
            and isinstance(item.get('hex'), str)
            and item.get('source_revision') == fw_rev
        ):
            return item['hex']
    for item in reversed(candidates):
        if isinstance(item, dict) and item.get('format') == 'hex' and isinstance(item.get('hex'), str):
            return item['hex']
    return None


async def _load_authorized_project(service, project_id: str, user_id: str | None = None) -> dict[str, Any]:
    identifier(project_id)
    if user_id:
        loaded = await service._load_from_db(project_id, user_id)
        if loaded is not None:
            try:
                mirror = service._load(project_id)
                if mirror.get('revision', 0) > loaded.get('revision', 0):
                    # The DB owner is authoritative; only accept a newer mirror
                    # that carries the same explicit tenant owner.
                    owner = mirror.get('_user_id')
                    if str(owner or '') == str(user_id):
                        loaded = mirror
            except HTTPException:
                pass
            return loaded
    try:
        project = service._load(project_id)
    except HTTPException:
        restored = await service.restore_project_from_db(project_id, user_id)
        if restored is None:
            fail(404, 'Project not found.')
        project = restored
    owner = project.get('_user_id')
    if user_id and str(owner or '') != str(user_id):
        fail(404, "Project not found on this account.")
    return project


async def _save_authorized_project(service, project: dict[str, Any], user_id: str | None = None) -> None:
    with service.lock:
        service._save(project)
    effective_owner = user_id or project.get('_user_id')
    if effective_owner:
        await service._save_to_db(project, str(effective_owner))


def record_software_diagnostics(
    project_id: str,
    events: list[dict[str, Any]],
    *,
    clear: bool = False,
) -> dict[str, Any]:
    identifier(project_id)
    accepted = 0
    with _DIAGNOSTICS_LOCK:
        bucket = [] if clear else list(_PROJECT_DIAGNOSTICS.get(project_id, []))
        for item in events[:40]:
            if not isinstance(item, dict):
                continue
            level = str(item.get('level') or 'info').lower()[:12]
            if level not in ('info', 'log', 'warn', 'error'):
                level = 'info'
            message = str(item.get('message') or '').strip()[:600]
            if not message:
                continue
            entry: dict[str, Any] = {
                'level': level,
                'message': message,
                'timestamp': str(item.get('timestamp') or _utc_iso())[:40],
            }
            if item.get('stack'):
                entry['stack'] = str(item['stack'])[:1000]
            bucket.append(entry)
            accepted += 1
        _PROJECT_DIAGNOSTICS[project_id] = bucket[-MAX_DIAGNOSTICS:]
        total = len(_PROJECT_DIAGNOSTICS[project_id])
    return {'accepted': accepted, 'count': total}


def read_software_diagnostics(project_id: str, *, clear: bool = False) -> dict[str, Any]:
    identifier(project_id)
    with _DIAGNOSTICS_LOCK:
        items = list(_PROJECT_DIAGNOSTICS.get(project_id, []))
        if clear:
            _PROJECT_DIAGNOSTICS[project_id] = []
    errors = [item for item in items if item.get('level') == 'error']
    warnings = [item for item in items if item.get('level') == 'warn']
    return {
        'project_id': project_id,
        'count': len(items),
        'error_count': len(errors),
        'warning_count': len(warnings),
        'diagnostics': items,
    }


async def enable_software_workspace(
    service,
    project_id: str,
    *,
    user_id: str | None = None,
) -> dict[str, Any]:
    """Mark the software workspace enabled on `project` so the Hardware | Software toggle is persisted."""
    project = await _load_authorized_project(service, project_id, user_id)
    was_enabled = isinstance(project.get('software'), dict) and bool(project['software'].get('enabled'))
    software = copy.deepcopy(ensure_software_workspace(project, enable=True))
    if not was_enabled:
        software['updated_at'] = now()
        project['software'] = software
        project['revision'] = int(project.get('revision', 1)) + 1
        project['updated_at'] = software['updated_at']
        await _save_authorized_project(service, project, user_id)
    return {
        'project_id': project['id'],
        'enabled': True,
        'revision': project['revision'],
    }


async def get_software_workspace(
    service,
    project_id: str,
    *,
    enable: bool = False,
    user_id: str | None = None,
) -> dict[str, Any]:
    project = await _load_authorized_project(service, project_id, user_id)
    was_enabled = isinstance(project.get('software'), dict) and bool(project['software'].get('enabled'))
    software = ensure_software_workspace(project, enable=enable)
    if enable and not was_enabled:
        await _save_authorized_project(service, project, user_id)

    files = dict(software['files'])
    bundle_html = assemble_companion_bundle(
        files,
        title=software.get('title') or project['name'],
        board=project['board'],
        baud_rate=software['baud_rate'],
        standalone=False,
    )
    latest_hex = _latest_project_hex(project)
    sketch_baud = extract_sketch_baud_rate((project.get('firmware') or {}).get('source'))
    diag = read_software_diagnostics(project_id)
    return {
        'project_id': project['id'],
        'project_name': project['name'],
        'board': project['board'],
        'revision': project['revision'],
        'enabled': bool(software.get('enabled')),
        'title': software.get('title') or project['name'],
        'description': software.get('description') or '',
        'baud_rate': software['baud_rate'],
        'sketch_baud_rate': sketch_baud,
        'baud_mismatch': bool(sketch_baud and sketch_baud != software['baud_rate']),
        'has_python_backend': has_backend_server_file(files),
        'hosted_slug': software.get('hosted_slug'),
        'files': files,
        'file_list': [
            {'path': path, 'bytes': len(content.encode('utf-8'))}
            for path, content in sorted(files.items())
        ],
        'bundle_html': bundle_html,
        'firmware_compiled': latest_hex is not None,
        'diagnostics': diag,
        'updated_at': software.get('updated_at'),
    }


async def list_software_files(
    service,
    project_id: str,
    *,
    enable: bool = False,
    user_id: str | None = None,
) -> dict[str, Any]:
    ws = await get_software_workspace(service, project_id, enable=enable, user_id=user_id)
    return {
        'project_id': ws['project_id'],
        'revision': ws['revision'],
        'enabled': ws['enabled'],
        'title': ws['title'],
        'baud_rate': ws['baud_rate'],
        'sketch_baud_rate': ws['sketch_baud_rate'],
        'baud_mismatch': ws['baud_mismatch'],
        'has_python_backend': ws['has_python_backend'],
        'hosted_slug': ws['hosted_slug'],
        'files': ws['file_list'],
        'count': len(ws['file_list']),
    }


async def read_software_file(
    service,
    project_id: str,
    path: str,
    *,
    enable: bool = False,
    user_id: str | None = None,
) -> dict[str, Any]:
    clean_path = validate_software_path(path)
    ws = await get_software_workspace(service, project_id, enable=enable, user_id=user_id)
    if clean_path not in ws['files']:
        fail(404, f'Software file {clean_path!r} not found. Call list_software_files first.')
    content = ws['files'][clean_path]
    return {
        'project_id': ws['project_id'],
        'path': clean_path,
        'content': content,
        'bytes': len(content.encode('utf-8')),
        'baud_rate': ws['baud_rate'],
        'revision': ws['revision'],
    }


async def write_software_files(
    service,
    project_id: str,
    files_patch: dict[str, str],
    *,
    baud_rate: int | None = None,
    title: str | None = None,
    description: str | None = None,
    user_id: str | None = None,
) -> dict[str, Any]:
    if not isinstance(files_patch, dict) or (
        not files_patch and baud_rate is None and title is None and description is None
    ):
        fail(400, 'Provide at least one file or software setting to update.')

    project = await _load_authorized_project(service, project_id, user_id)
    software = copy.deepcopy(ensure_software_workspace(project, enable=True))
    merged_files = dict(software.get('files') or {})

    for raw_path, content in files_patch.items():
        clean_path = validate_software_path(raw_path)
        if not isinstance(content, str):
            fail(400, f'Content for {clean_path!r} must be a UTF-8 string.')
        if '\x00' in content:
            fail(400, f'Content for {clean_path!r} cannot contain NUL bytes.')
        encoded_len = len(content.encode('utf-8'))
        if encoded_len > MAX_FILE_BYTES:
            fail(400, f'Software file {clean_path!r} exceeds {MAX_FILE_BYTES} bytes.')
        merged_files[clean_path] = content

    if len(merged_files) > MAX_SOFTWARE_FILES:
        fail(400, f'Companion software workspace supports at most {MAX_SOFTWARE_FILES} files.')
    total_bytes = sum(len(text.encode('utf-8')) for text in merged_files.values())
    if total_bytes > MAX_WORKSPACE_BYTES:
        fail(400, f'Companion software workspace exceeds {MAX_WORKSPACE_BYTES} total bytes.')

    sketch_baud = extract_sketch_baud_rate((project.get('firmware') or {}).get('source'))
    if baud_rate is not None:
        software['baud_rate'] = validate_baud_rate(baud_rate)
    elif sketch_baud in ALLOWED_BAUD_RATES and software.get('baud_rate') != sketch_baud:
        # Auto-sync software baud rate to firmware Serial.begin() when not explicitly overridden
        software['baud_rate'] = sketch_baud

    if title is not None:
        cleaned_title = title.strip()[:120]
        if not cleaned_title:
            fail(400, 'Software title cannot be empty.')
        software['title'] = cleaned_title
    if description is not None:
        software['description'] = description.strip()[:1000]

    software['enabled'] = True
    software['files'] = merged_files
    software['updated_at'] = now()
    project['software'] = software
    project['revision'] = int(project.get('revision', 1)) + 1
    project['updated_at'] = software['updated_at']
    await _save_authorized_project(service, project, user_id)

    # Deploy to Software Box if a backend server file (server.py / app.py / server.js) is present
    box_status: dict[str, Any] | None = None
    if has_backend_server_file(merged_files):
        try:
            box_status = await software_box.deploy(
                project_box_id(project['id']),
                merged_files,
                start_command=software.get('start_command'),
            )
        except Exception as exc:
            logger.warning('Software Box deploy warning for %s: %s', project['id'], exc)
            box_status = {'ok': False, 'error': str(exc)}

    bundle_html = assemble_companion_bundle(
        merged_files,
        title=software['title'],
        board=project['board'],
        baud_rate=software['baud_rate'],
        standalone=False,
    )
    return {
        'project_id': project['id'],
        'revision': project['revision'],
        'title': software['title'],
        'description': software.get('description', ''),
        'baud_rate': software['baud_rate'],
        'sketch_baud_rate': sketch_baud,
        'baud_mismatch': bool(sketch_baud and sketch_baud != software['baud_rate']),
        'has_python_backend': has_backend_server_file(merged_files),
        'software_box': box_status,
        'hosted_slug': software.get('hosted_slug'),
        'updated_files': sorted(files_patch.keys()),
        'file_list': [
            {'path': p, 'bytes': len(c.encode('utf-8'))}
            for p, c in sorted(merged_files.items())
        ],
        'files': merged_files,
        'bundle_html': bundle_html,
    }


async def edit_software_file(
    service,
    project_id: str,
    path: str,
    old_text: str,
    new_text: str,
    *,
    user_id: str | None = None,
) -> dict[str, Any]:
    """Surgically replace `old_text` with `new_text` inside a companion software file."""
    clean_path = validate_software_path(path)
    if not old_text:
        fail(400, 'old_text cannot be empty when editing a software file.')
    current = await read_software_file(service, project_id, clean_path, user_id=user_id)
    source = current['content']
    if old_text not in source:
        fail(
            400,
            f'Exact old_text snippet was not found in {clean_path!r}. Call read_software_file first.',
        )
    updated_content = source.replace(old_text, new_text, 1)
    return await write_software_files(
        service,
        project_id,
        {clean_path: updated_content},
        user_id=user_id,
    )


async def exec_in_software_box(
    service,
    project_id: str,
    command: str,
    *,
    timeout_s: float = 25.0,
    user_id: str | None = None,
) -> dict[str, Any]:
    """Run an OpenCode shell/Python/Node/SQLite command in the project's Software Box and sync file changes."""
    project = await _load_authorized_project(service, project_id, user_id)
    was_enabled = isinstance(project.get('software'), dict) and bool(project['software'].get('enabled'))
    software = copy.deepcopy(ensure_software_workspace(project, enable=True))
    before_files = dict(software.get('files') or {})

    try:
        exec_res = await software_box.exec_command(
            project_box_id(project['id']),
            command,
            timeout_s=timeout_s,
            files=before_files,
        )
    except ValueError as exc:
        fail(400, str(exc))
    except RuntimeError as exc:
        fail(502, str(exc))

    disk_files = exec_res.get('workspace_files')
    changed_paths: list[str] = []
    if isinstance(disk_files, dict):
        merged = dict(before_files)
        for rel_path, content in disk_files.items():
            if len(merged) >= MAX_SOFTWARE_FILES and rel_path not in merged:
                continue
            if before_files.get(rel_path) != content:
                merged[rel_path] = content
                changed_paths.append(rel_path)
        if changed_paths or not was_enabled:
            software['enabled'] = True
            software['files'] = merged
            software['updated_at'] = now()
            project['software'] = software
            project['revision'] = int(project.get('revision', 1)) + 1
            project['updated_at'] = software['updated_at']
            await _save_authorized_project(service, project, user_id)
    elif not was_enabled:
        software['enabled'] = True
        software['updated_at'] = now()
        project['software'] = software
        project['revision'] = int(project.get('revision', 1)) + 1
        project['updated_at'] = software['updated_at']
        await _save_authorized_project(service, project, user_id)

    return {
        'ok': exec_res.get('ok', False),
        'project_id': project['id'],
        'revision': project['revision'],
        'command': command,
        'exit_code': exec_res.get('exit_code'),
        'timed_out': exec_res.get('timed_out', False),
        'duration_ms': exec_res.get('duration_ms'),
        'stdout': exec_res.get('stdout', ''),
        'stderr': exec_res.get('stderr', ''),
        'synced_files': sorted(changed_paths),
    }


async def manage_project_software_server(
    service,
    project_id: str,
    action: str,
    *,
    start_command: str | None = None,
    user_id: str | None = None,
) -> dict[str, Any]:
    """Start, restart, stop, or inspect status/logs of the project's Software Box server."""
    project = await _load_authorized_project(service, project_id, user_id)
    was_enabled = isinstance(project.get('software'), dict) and bool(project['software'].get('enabled'))
    software = copy.deepcopy(ensure_software_workspace(project, enable=True))
    if start_command is not None or not was_enabled:
        if start_command is not None:
            software['start_command'] = start_command.strip()[:500] or None
        software['enabled'] = True
        software['updated_at'] = now()
        project['software'] = software
        await _save_authorized_project(service, project, user_id)

    effective_cmd = start_command if start_command is not None else software.get('start_command')
    try:
        res = await software_box.manage_server(
            project_box_id(project['id']),
            action,
            files=dict(software.get('files') or {}),
            start_command=effective_cmd,
        )
    except ValueError as exc:
        fail(400, str(exc))
    except RuntimeError as exc:
        fail(502, str(exc))
    return {'project_id': project['id'], **res}


async def request_project_software_endpoint(
    service,
    project_id: str,
    method: str,
    path: str,
    *,
    body: Any = None,
    user_id: str | None = None,
) -> dict[str, Any]:
    """Send an HTTP test request to the project's running Software Box backend."""
    project = await _load_authorized_project(service, project_id, user_id)
    software = ensure_software_workspace(project)
    subpath, qparams = _split_proxy_target(path)
    return await software_box.proxy(
        project_box_id(project['id']),
        method,
        subpath,
        query_params=qparams,
        json_body=_decode_proxy_body(body),
        files=dict(software.get('files') or {}),
    )


async def delete_software_file(
    service,
    project_id: str,
    path: str,
    *,
    user_id: str | None = None,
) -> dict[str, Any]:
    clean_path = validate_software_path(path)
    if clean_path == 'index.html':
        fail(400, 'index.html is the companion app entry point and cannot be deleted.')

    project = await _load_authorized_project(service, project_id, user_id)
    software = copy.deepcopy(ensure_software_workspace(project))
    files = dict(software.get('files') or {})
    if clean_path not in files:
        fail(404, f'Software file {clean_path!r} not found.')

    del files[clean_path]
    software['files'] = files
    software['updated_at'] = now()
    project['software'] = software
    project['revision'] = int(project.get('revision', 1)) + 1
    project['updated_at'] = software['updated_at']
    await _save_authorized_project(service, project, user_id)

    bundle_html = assemble_companion_bundle(
        files,
        title=software['title'],
        board=project['board'],
        baud_rate=software['baud_rate'],
        standalone=False,
    )
    return {
        'project_id': project['id'],
        'deleted': clean_path,
        'revision': project['revision'],
        'file_list': [
            {'path': p, 'bytes': len(c.encode('utf-8'))}
            for p, c in sorted(files.items())
        ],
        'files': files,
        'bundle_html': bundle_html,
    }


async def export_standalone_package(
    service,
    project_id: str,
    *,
    user_id: str | None = None,
) -> dict[str, Any]:
    """Generate a full deployable full-stack repository bundle (ZIP/Vercel/Render/Docker)."""
    project = await _load_authorized_project(service, project_id, user_id)
    software = ensure_software_workspace(project)
    files = dict(software['files'])
    app_title = software.get('title') or project['name']
    standalone_html = assemble_companion_bundle(
        files,
        title=app_title,
        board=project['board'],
        baud_rate=software['baud_rate'],
        standalone=True,
    )
    latest_hex = _latest_project_hex(project)
    slug = software.get('hosted_slug') or normalize_slug(app_title)
    board_name = BOARD_CONFIG.get(project['board'], {}).get('name', project['board'])

    deploy_files: dict[str, str] = {
        'index.html': standalone_html,
        'vercel.json': json.dumps(
            {
                'version': 2,
                'headers': [
                    {
                        'source': '/(.*)',
                        'headers': [
                            {'key': 'Permissions-Policy', 'value': 'serial=(self)'},
                        ],
                    }
                ],
            },
            indent=2,
        )
        + '\n',
        'netlify.toml': '[[headers]]\n  for = "/*"\n  [headers.values]\n    Permissions-Policy = "serial=(self)"\n',
        'hardware/sketch.ino': (project.get('firmware') or {}).get('source') or '',
        'README.md': (
            f'# {app_title}\n\n'
            f'Exported from **WireUp Full-Stack Studio** (`https://wireup.space`).\n\n'
            f'- **Target Board:** {board_name} (`{project["board"]}`)\n'
            f'- **Serial Baud Rate:** `{software["baud_rate"]}`\n\n'
            '## Quick Start\n\n'
            '1. Flash `hardware/sketch.ino` (or precompiled `hardware/firmware.hex`) to your board.\n'
            '2. Deploy `index.html` + `vercel.json` directly to Vercel/Netlify, or open `src/` to edit individual source files.\n'
        ),
    }

    # Include editable multi-file sources under src/
    for rel_path, content in sorted(files.items()):
        deploy_files[f'src/{rel_path}'] = content

    if 'server.py' in files and files['server.py'].strip():
        deploy_files['server.py'] = files['server.py']
        deploy_files['requirements.txt'] = 'fastapi>=0.115.0\nuvicorn[standard]>=0.32.0\n'
        deploy_files['Dockerfile'] = (
            'FROM python:3.12-slim\n'
            'WORKDIR /app\n'
            'COPY requirements.txt .\n'
            'RUN pip install --no-cache-dir -r requirements.txt\n'
            'COPY . .\n'
            'ENV PORT=8000\n'
            'CMD ["sh", "-c", "uvicorn server:app --host 0.0.0.0 --port ${PORT:-8000}"]\n'
        )

    if project.get('libraries'):
        deploy_files['hardware/libraries.txt'] = '\n'.join(project['libraries']) + '\n'
    if latest_hex:
        deploy_files['hardware/firmware.hex'] = latest_hex

    return {
        'project_id': project['id'],
        'slug': slug,
        'title': app_title,
        'board': project['board'],
        'baud_rate': software['baud_rate'],
        'standalone_html': standalone_html,
        'deploy_files': deploy_files,
    }


# ---------------------------------------------------------------------------
# Live Hosted Apps Persistence (PostgreSQL HostedApp + Local JSON Mirror)
# ---------------------------------------------------------------------------
def _hosted_apps_dir(service) -> Path:
    return Path(service.data_dir) / '_hosted_apps'


def _hosted_json_path(service, slug: str) -> Path:
    return _hosted_apps_dir(service) / f'{slug}.json'


def _save_hosted_json(service, record: dict[str, Any]) -> None:
    directory = _hosted_apps_dir(service)
    directory.mkdir(parents=True, exist_ok=True)
    dest = _hosted_json_path(service, record['slug'])
    tmp = dest.with_suffix(f'.{uuid.uuid4().hex}.tmp')
    try:
        tmp.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def _load_hosted_json(service, slug: str) -> dict[str, Any] | None:
    path = _hosted_json_path(service, slug)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return None


async def _load_hosted_db(slug: str) -> dict[str, Any] | None:
    try:
        from sqlalchemy import select
        from backend.wireup.core.database import AsyncSessionLocal
        from backend.wireup.core.db_models import HostedApp

        async with AsyncSessionLocal() as db:
            res = await db.execute(select(HostedApp).where(HostedApp.slug == slug))
            row = res.scalar_one_or_none()
            if row is None:
                return None
            return {
                'id': row.id,
                'slug': row.slug,
                'project_id': row.project_id,
                'owner_id': row.owner_id,
                'title': row.title,
                'description': row.description or '',
                'board': row.board,
                'baud_rate': row.baud_rate,
                'files': row.files or {},
                'bundle_html': row.bundle_html,
                'firmware_hex': row.firmware_hex,
                'firmware_source': row.firmware_source,
                'allow_flash': bool(row.allow_flash),
                'is_public': bool(row.is_public),
                'revision': row.revision,
                'created_at': row.created_at.isoformat() if row.created_at else _utc_iso(),
                'updated_at': row.updated_at.isoformat() if row.updated_at else _utc_iso(),
            }
    except Exception as exc:
        logger.debug('HostedApp DB lookup skipped/failed for %s: %s', slug, exc)
        return None


async def _save_hosted_db(record: dict[str, Any]) -> bool:
    try:
        from sqlalchemy import select
        from backend.wireup.core.database import AsyncSessionLocal
        from backend.wireup.core.db_models import HostedApp

        async with AsyncSessionLocal() as db:
            res = await db.execute(select(HostedApp).where(HostedApp.slug == record['slug']))
            existing = res.scalar_one_or_none()
            if existing is not None:
                existing.project_id = record['project_id']
                existing.owner_id = record['owner_id']
                existing.title = record['title']
                existing.description = record.get('description', '')
                existing.board = record['board']
                existing.baud_rate = record['baud_rate']
                existing.files = record['files']
                existing.bundle_html = record['bundle_html']
                existing.firmware_hex = record.get('firmware_hex')
                existing.firmware_source = record.get('firmware_source')
                existing.allow_flash = bool(record.get('allow_flash', True))
                existing.is_public = bool(record.get('is_public', True))
                existing.revision = int(record.get('revision', 1))
                existing.updated_at = datetime.now(timezone.utc)
            else:
                db.add(
                    HostedApp(
                        id=record['id'],
                        slug=record['slug'],
                        project_id=record['project_id'],
                        owner_id=record['owner_id'],
                        title=record['title'],
                        description=record.get('description', ''),
                        board=record['board'],
                        baud_rate=record['baud_rate'],
                        files=record['files'],
                        bundle_html=record['bundle_html'],
                        firmware_hex=record.get('firmware_hex'),
                        firmware_source=record.get('firmware_source'),
                        allow_flash=bool(record.get('allow_flash', True)),
                        is_public=bool(record.get('is_public', True)),
                        revision=int(record.get('revision', 1)),
                    )
                )
            await db.commit()
            return True
    except Exception as exc:
        logger.debug('HostedApp DB save skipped/failed for %s: %s', record.get('slug'), exc)
        return False


def _public_origin() -> str:
    """The public frontend origin that serves `/apps/<slug>` (no trailing slash)."""

    explicit = (os.getenv('WIREUP_PUBLIC_URL') or '').strip().rstrip('/')
    if explicit:
        return explicit
    for value in (os.getenv('WIREUP_ALLOWED_ORIGINS') or '').split(','):
        candidate = value.strip().rstrip('/')
        if candidate:
            return candidate
    return ''


def _public_hosted_payload(record: dict[str, Any], *, include_bundle: bool = True) -> dict[str, Any]:
    files = record.get('files') or {}
    url_path = f"/apps/{record['slug']}"
    origin = _public_origin()
    payload = {
        'id': record['id'],
        'slug': record['slug'],
        'url_path': url_path,
        # Absolute URL the agent can hand the user directly; empty when the
        # deployment hasn't declared its public origin.
        'app_url': f'{origin}{url_path}' if origin else '',
        'project_id': record['project_id'],
        'title': record['title'],
        'description': record.get('description', ''),
        'board': record['board'],
        'board_name': BOARD_CONFIG.get(record['board'], {}).get('name', record['board']),
        'baud_rate': record['baud_rate'],
        'has_python_backend': has_backend_server_file(files),
        'allow_flash': bool(record.get('allow_flash', True)),
        'has_firmware_hex': bool(record.get('allow_flash', True) and record.get('firmware_hex')),
        'revision': record.get('revision', 1),
        'created_at': record.get('created_at'),
        'updated_at': record.get('updated_at'),
    }
    if include_bundle:
        payload['bundle_html'] = record['bundle_html']
        payload['files'] = files
        if record.get('allow_flash', True) and record.get('firmware_hex'):
            payload['firmware_hex'] = record['firmware_hex']
            payload['firmware_source'] = record.get('firmware_source')
    return payload


async def publish_hosted_app(
    service,
    project_id: str,
    *,
    slug: str | None = None,
    title: str | None = None,
    description: str | None = None,
    baud_rate: int | None = None,
    allow_flash: bool = True,
    owner_id: str | None = None,
) -> dict[str, Any]:
    project = await _load_authorized_project(service, project_id, owner_id)
    software = copy.deepcopy(ensure_software_workspace(project))

    effective_owner = str(owner_id or project.get('_user_id') or 'local')
    app_title = (title or software.get('title') or project['name']).strip()[:120]
    if not app_title:
        fail(400, 'Hosted app title cannot be empty.')
    app_desc = (description if description is not None else software.get('description', '')).strip()[:1000]
    app_baud = validate_baud_rate(baud_rate if baud_rate is not None else software.get('baud_rate', 9600))

    if slug is not None and slug.strip():
        candidate_slug = slug.strip().lower()
        if not SLUG_RE.match(candidate_slug):
            fail(
                400,
                'Invalid slug. Use 3-63 lowercase letters, digits, and single hyphens '
                '(e.g. "temp-monitor-ui").',
            )
    elif software.get('hosted_slug') and SLUG_RE.match(str(software['hosted_slug'])):
        candidate_slug = str(software['hosted_slug'])
    else:
        base = normalize_slug(app_title)
        candidate_slug = f'{base[:54]}-{project["id"][:6]}'

    existing = await _load_hosted_db(candidate_slug) or _load_hosted_json(service, candidate_slug)
    if (existing is not None and owner_id and str(existing.get('owner_id') or '') not in
            (str(owner_id),) and not (
                os.getenv('WIREUP_DEPLOYMENT', '').strip().lower() != 'production'
                and existing.get('owner_id') == 'local'
            )):
        fail(403, "You don't have permission to update this hosted app.")
    if existing is not None and existing.get('project_id') != project['id']:
        if slug is None:
            candidate_slug = f'{normalize_slug(app_title)[:50]}-{uuid.uuid4().hex[:6]}'
            existing = None
        else:
            fail(409, f'Slug {candidate_slug!r} is already published by another project.')

    files = dict(software['files'])
    bundle_html = assemble_companion_bundle(
        files,
        title=app_title,
        board=project['board'],
        baud_rate=app_baud,
        standalone=False,
    )
    latest_hex = _latest_project_hex(project) if allow_flash else None
    fw_source = ((project.get('firmware') or {}).get('source') or '') if allow_flash else None

    timestamp = _utc_iso()
    record = {
        'id': existing['id'] if existing else uuid.uuid4().hex,
        'slug': candidate_slug,
        'project_id': project['id'],
        'owner_id': effective_owner,
        'title': app_title,
        'description': app_desc,
        'board': project['board'],
        'baud_rate': app_baud,
        'files': files,
        'bundle_html': bundle_html,
        'firmware_hex': latest_hex,
        'firmware_source': fw_source,
        'allow_flash': bool(allow_flash),
        'is_public': True,
        'revision': int(existing.get('revision', 0) + 1) if existing else 1,
        'created_at': existing.get('created_at', timestamp) if existing else timestamp,
        'updated_at': timestamp,
    }

    await _save_hosted_db(record)
    _save_hosted_json(service, record)

    if has_backend_server_file(files):
        try:
            await software_box.deploy(
                hosted_box_id(candidate_slug),
                files,
                start_command=software.get('start_command'),
            )
        except Exception as exc:
            logger.warning('Software Box deploy warning for hosted app %s: %s', candidate_slug, exc)

    software['enabled'] = True
    software['title'] = app_title
    software['description'] = app_desc
    software['baud_rate'] = app_baud
    software['hosted_slug'] = candidate_slug
    software['updated_at'] = timestamp
    project['software'] = software
    project['revision'] = int(project.get('revision', 1)) + 1
    project['updated_at'] = timestamp
    await _save_authorized_project(service, project, owner_id)

    return _public_hosted_payload(record, include_bundle=False)


async def get_hosted_app(service, slug: str) -> dict[str, Any]:
    clean = (slug or '').strip().lower()
    if not SLUG_RE.match(clean):
        fail(404, 'Hosted app not found.')
    record = await _load_hosted_db(clean)
    if record is None:
        record = _load_hosted_json(service, clean)
    if record is None or not record.get('is_public', True):
        fail(404, 'Hosted app not found.')
    return _public_hosted_payload(record, include_bundle=True)


async def list_hosted_apps(service, *, owner_id: str | None = None) -> dict[str, Any]:
    by_slug: dict[str, dict[str, Any]] = {}
    try:
        from sqlalchemy import select
        from backend.wireup.core.database import AsyncSessionLocal
        from backend.wireup.core.db_models import HostedApp

        async with AsyncSessionLocal() as db:
            query = select(HostedApp).order_by(HostedApp.updated_at.desc())
            if owner_id:
                query = query.where(HostedApp.owner_id == str(owner_id))
            res = await db.execute(query)
            for row in res.scalars().all():
                by_slug[row.slug] = _public_hosted_payload(
                    {
                        'id': row.id,
                        'slug': row.slug,
                        'project_id': row.project_id,
                        'owner_id': row.owner_id,
                        'title': row.title,
                        'description': row.description or '',
                        'board': row.board,
                        'baud_rate': row.baud_rate,
                        'files': row.files or {},
                        'bundle_html': row.bundle_html,
                        'firmware_hex': row.firmware_hex,
                        'allow_flash': row.allow_flash,
                        'revision': row.revision,
                        'created_at': row.created_at.isoformat() if row.created_at else None,
                        'updated_at': row.updated_at.isoformat() if row.updated_at else None,
                    },
                    include_bundle=False,
                )
    except Exception as exc:
        logger.debug('HostedApp DB listing skipped/failed: %s', exc)

    directory = _hosted_apps_dir(service)
    if directory.is_dir():
        for path in sorted(directory.glob('*.json')):
            rec = _load_hosted_json(service, path.stem)
            if not rec:
                continue
            if owner_id and str(rec.get('owner_id') or '') != str(owner_id):
                if not (os.getenv('WIREUP_DEPLOYMENT', '').strip().lower() != 'production'
                        and rec.get('owner_id') == 'local'):
                    continue
            by_slug.setdefault(rec['slug'], _public_hosted_payload(rec, include_bundle=False))

    apps = sorted(by_slug.values(), key=lambda item: str(item.get('updated_at') or ''), reverse=True)
    return {'apps': apps, 'count': len(apps)}


async def unpublish_hosted_app(service, slug: str, *, owner_id: str | None = None) -> dict[str, Any]:
    clean = (slug or '').strip().lower()
    if not SLUG_RE.match(clean):
        fail(404, 'Hosted app not found.')

    record = await _load_hosted_db(clean) or _load_hosted_json(service, clean)
    if record is None:
        fail(404, 'Hosted app not found.')
    if owner_id and str(record.get('owner_id') or '') != str(owner_id):
        if not (os.getenv('WIREUP_DEPLOYMENT', '').strip().lower() != 'production'
                and record.get('owner_id') == 'local'):
            fail(404, 'Hosted app not found on this account.')

    try:
        from sqlalchemy import select
        from backend.wireup.core.database import AsyncSessionLocal
        from backend.wireup.core.db_models import HostedApp

        async with AsyncSessionLocal() as db:
            res = await db.execute(select(HostedApp).where(HostedApp.slug == clean))
            row = res.scalar_one_or_none()
            if row is not None:
                await db.delete(row)
                await db.commit()
    except Exception as exc:
        logger.debug('HostedApp DB delete skipped/failed for %s: %s', clean, exc)

    _hosted_json_path(service, clean).unlink(missing_ok=True)
    return {'unpublished': clean, 'project_id': record.get('project_id')}


# ---------------------------------------------------------------------------
# FastAPI Request Schemas & Router Factory
# ---------------------------------------------------------------------------
class WriteSoftwarePayload(BaseModel):
    model_config = ConfigDict(extra='forbid')
    files: dict[str, str] = Field(default_factory=dict)
    baud_rate: int | None = None
    title: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=1000)


class SoftwareDiagnosticsPayload(BaseModel):
    model_config = ConfigDict(extra='forbid')
    events: list[dict[str, Any]] = Field(default_factory=list, max_length=50)
    clear: bool = False


class PublishHostedAppPayload(BaseModel):
    model_config = ConfigDict(extra='forbid')
    project_id: str = Field(min_length=1, max_length=64)
    slug: str | None = Field(default=None, max_length=64)
    title: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    baud_rate: int | None = None
    allow_flash: bool = True


class SoftwareProxyPayload(BaseModel):
    model_config = ConfigDict(extra='forbid')
    method: str = Field(default='GET', max_length=12)
    path: str = Field(default='/api/telemetry', max_length=256)
    body: str | dict[str, Any] | list[Any] | None = None


class SoftwareExecPayload(BaseModel):
    model_config = ConfigDict(extra='forbid')
    command: str = Field(min_length=1, max_length=4000)
    timeout_s: float = Field(default=25.0, ge=1.0, le=60.0)


class SoftwareServerPayload(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: str = Field(default='status', max_length=24)
    start_command: str | None = Field(default=None, max_length=500)


class TelemetryBody(BaseModel):
    model_config = ConfigDict(extra='allow')
    points: list[dict[str, Any]] | None = None
    metric: str | None = None
    value: float | None = None
    unit: str | None = None
    seed: bool | None = None


def _split_proxy_target(raw_path: str) -> tuple[str, dict[str, str]]:
    parsed = urlsplit(raw_path if raw_path.startswith('/') else f'/{raw_path}')
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    return parsed.path or '/', params


def _decode_proxy_body(raw_body: str | dict[str, Any] | list[Any] | None) -> Any:
    if raw_body is None:
        return None
    if isinstance(raw_body, (dict, list)):
        return raw_body
    if isinstance(raw_body, str) and raw_body.strip():
        try:
            return json.loads(raw_body)
        except Exception:
            return {'raw': raw_body}
    return None


def create_software_router(hardware_service) -> APIRouter:
    from backend.wireup.software.software_verification import analyze_software_contract, verify_fullstack

    router = APIRouter(tags=['software'])

    @router.get('/api/software/status')
    async def software_box_status_route():
        return await software_box.status()

    @router.get('/api/software/projects/{project_id}/software')
    async def get_software_route(
        project_id: str,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        return await get_software_workspace(hardware_service, project_id, user_id=user_id)

    @router.post('/api/software/projects/{project_id}/enable')
    async def enable_software_route(
        project_id: str,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        return await enable_software_workspace(hardware_service, project_id, user_id=user_id)

    @router.put('/api/software/projects/{project_id}/software/files')
    async def write_software_route(
        project_id: str,
        payload: WriteSoftwarePayload,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        return await write_software_files(
            hardware_service,
            project_id,
            payload.files,
            baud_rate=payload.baud_rate,
            title=payload.title,
            description=payload.description,
            user_id=user_id,
        )

    @router.delete('/api/software/projects/{project_id}/software/files')
    async def delete_software_route(
        project_id: str,
        path: str = Query(..., min_length=1, max_length=80),
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        return await delete_software_file(hardware_service, project_id, path, user_id=user_id)

    @router.post('/api/software/projects/{project_id}/diagnostics')
    async def post_software_diagnostics_route(
        project_id: str,
        payload: SoftwareDiagnosticsPayload,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        await _load_authorized_project(hardware_service, project_id, user_id)
        return record_software_diagnostics(project_id, payload.events, clear=payload.clear)

    @router.get('/api/software/projects/{project_id}/diagnostics')
    async def get_software_diagnostics_route(
        project_id: str,
        clear: bool = False,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        await _load_authorized_project(hardware_service, project_id, user_id)
        return read_software_diagnostics(project_id, clear=clear)

    @router.get('/api/software/projects/{project_id}/logs')
    async def get_software_logs_route(
        project_id: str,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        await _load_authorized_project(hardware_service, project_id, user_id)
        return await software_box.logs(project_box_id(project_id))

    @router.post('/api/software/projects/{project_id}/exec')
    async def exec_project_software_route(
        project_id: str,
        payload: SoftwareExecPayload,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        return await exec_in_software_box(
            hardware_service,
            project_id,
            payload.command,
            timeout_s=payload.timeout_s,
            user_id=user_id,
        )

    @router.post('/api/software/projects/{project_id}/server')
    async def manage_project_software_server_route(
        project_id: str,
        payload: SoftwareServerPayload,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        return await manage_project_software_server(
            hardware_service,
            project_id,
            payload.action,
            start_command=payload.start_command,
            user_id=user_id,
        )

    @router.get('/api/software/projects/{project_id}/contract')
    async def get_software_contract_route(
        project_id: str,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        project = await _load_authorized_project(hardware_service, project_id, user_id)
        software = ensure_software_workspace(project)
        return analyze_software_contract(project, software['files'], software['baud_rate'])

    @router.post('/api/software/projects/{project_id}/verify')
    async def verify_project_fullstack_route(
        project_id: str,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        return await verify_fullstack(hardware_service, project_id, user_id=user_id)

    @router.get('/api/software/projects/{project_id}/telemetry')
    async def query_project_telemetry_route(
        project_id: str,
        metric: str = 'temperature',
        bucket: str = 'minute',
        limit: int = 60,
        autoseed: bool = False,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        await _load_authorized_project(hardware_service, project_id, user_id)
        return await software_box.query_telemetry(
            project_box_id(project_id),
            metric=metric,
            bucket=bucket,
            limit=limit,
            autoseed=autoseed,
        )

    @router.post('/api/software/projects/{project_id}/telemetry')
    async def ingest_project_telemetry_route(
        project_id: str,
        payload: TelemetryBody,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        await _load_authorized_project(hardware_service, project_id, user_id)
        raw = payload.model_dump(exclude_none=True)
        res = await software_box.proxy(project_box_id(project_id), 'POST', '/api/telemetry', json_body=raw)
        return res.get('json') or res

    @router.post('/api/software/projects/{project_id}/proxy')
    async def proxy_project_software_route(
        project_id: str,
        payload: SoftwareProxyPayload,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        project = await _load_authorized_project(hardware_service, project_id, user_id)
        software = ensure_software_workspace(project)
        subpath, qparams = _split_proxy_target(payload.path)
        res = await software_box.proxy(
            project_box_id(project['id']),
            payload.method,
            subpath,
            query_params=qparams,
            json_body=_decode_proxy_body(payload.body),
            files=software['files'],
        )
        return res

    @router.get('/api/software/projects/{project_id}/export')
    async def export_standalone_route(
        project_id: str,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        return await export_standalone_package(hardware_service, project_id, user_id=user_id)

    @router.post('/api/hosted-apps')
    async def publish_hosted_app_route(
        payload: PublishHostedAppPayload,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        return await publish_hosted_app(
            hardware_service,
            payload.project_id,
            slug=payload.slug,
            title=payload.title,
            description=payload.description,
            baud_rate=payload.baud_rate,
            allow_flash=payload.allow_flash,
            owner_id=user_id,
        )

    @router.get('/api/hosted-apps')
    async def list_hosted_apps_route(
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        return await list_hosted_apps(hardware_service, owner_id=user_id)

    @router.get('/api/hosted-apps/{slug}')
    async def get_public_hosted_app_route(slug: str):
        return await get_hosted_app(hardware_service, slug)

    @router.get('/api/hosted-apps/{slug}/telemetry')
    async def get_public_hosted_telemetry_route(
        slug: str,
        metric: str = 'temperature',
        bucket: str = 'minute',
        limit: int = 60,
        autoseed: bool = False,
    ):
        app_rec = await get_hosted_app(hardware_service, slug)
        return await software_box.query_telemetry(
            hosted_box_id(app_rec['slug']),
            metric=metric,
            bucket=bucket,
            limit=limit,
            autoseed=autoseed,
        )

    @router.post('/api/hosted-apps/{slug}/telemetry')
    async def post_public_hosted_telemetry_route(slug: str, payload: TelemetryBody):
        app_rec = await get_hosted_app(hardware_service, slug)
        raw = payload.model_dump(exclude_none=True)
        res = await software_box.proxy(hosted_box_id(app_rec['slug']), 'POST', '/api/telemetry', json_body=raw)
        return res.get('json') or res

    @router.post('/api/hosted-apps/{slug}/proxy')
    async def proxy_public_hosted_app_route(slug: str, payload: SoftwareProxyPayload):
        app_rec = await get_hosted_app(hardware_service, slug)
        subpath, qparams = _split_proxy_target(payload.path)
        return await software_box.proxy(
            hosted_box_id(app_rec['slug']),
            payload.method,
            subpath,
            query_params=qparams,
            json_body=_decode_proxy_body(payload.body),
            files=app_rec.get('files') or {},
        )

    @router.delete('/api/hosted-apps/{slug}')
    async def unpublish_hosted_app_route(
        slug: str,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        return await unpublish_hosted_app(hardware_service, slug, owner_id=user_id)

    return router
