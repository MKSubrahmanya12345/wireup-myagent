'use strict'
/**
 * Minimal Electron shell for wireup-mcp.
 *
 * Browser dev is untouched: Vite still owns http://127.0.0.1:5173 and proxies
 * /api itself. In packaged mode the SPA is served from a loopback-only Node
 * HTTP server (never file://) so BrowserRouter history and absolute /api paths
 * work. That server also proxies /api* — WebSocket upgrades included — to the
 * already-running backend.
 *
 * The backend is started and health-checked here (not in the launcher) using
 * Node's own HTTP client — no `curl`, no `timeout`, no extra command windows.
 * The backend runs as a hidden child of this app so closing any launcher
 * window can never kill it.
 */

const { app, BrowserWindow, ipcMain, shell } = require('electron')
const { spawn, spawnSync } = require('child_process')
const fs = require('fs')
const http = require('http')
const path = require('path')

// Browser dev gets the ESP Wi-Fi and Android bridges from Vite plugins. The
// packaged loopback server hosts the same endpoints/WS channels here so the
// installed app matches the browser app.
const { createLocalBridges } = require('./local-bridges.cjs')

const HOST = '127.0.0.1'
// The local agent runs beside the installed app on 127.0.0.1:4097. Keep its
// sign-in in an in-app window (rather than the system browser) so the HttpOnly
// cookie lands in the same Electron session the renderer uses for API calls.
// An explicit AGENT_BASE_URL still overrides this for a hosted build.
const AGENT_ORIGIN = (() => {
  const configured = (process.env.AGENT_BASE_URL || process.env.VITE_AGENT_BASE_URL || '').trim()
  if (configured) {
    try {
      return new URL(configured).origin
    } catch { /* fall through */ }
  }
  if (app.isPackaged || process.env.WIREUP_PROD === '1') {
    return 'http://127.0.0.1:4097'
  }
  return 'https://wireup-agent.onrender.com'
})()
const ROOT = app.isPackaged ? path.join(process.resourcesPath, 'app') : path.join(__dirname, '..')
const IS_PROD = app.isPackaged || process.env.WIREUP_PROD === '1'
const BACKEND_PORT = parsePort(process.env.BACKEND_PORT)
const DIST_DIR = process.env.WIREUP_DIST_DIR
  ? path.resolve(process.env.WIREUP_DIST_DIR)
  : path.join(ROOT, 'frontend', 'dist')

// The Linux installer archive runs this same packaged executable with
// --installer. That hosts the installer renderer instead of the main app, so
// the UI is identical to Windows without shipping a second Electron binary.
const INSTALLER_MODE = process.argv.includes('--installer') || process.env.WIREUP_INSTALLER_MODE === '1'
// The installer GUI and the installed app share this executable. Give them
// separate Electron profiles so their single-instance locks cannot block each
// other (and so the installer cannot steal the app's backend ownership).
if (INSTALLER_MODE) {
  const profile = app.getPath('userData')
  app.setPath('userData', path.join(path.dirname(profile), `${path.basename(profile)}-installer`))
}
const INSTALLER_DIR = process.env.WIREUP_INSTALLER_DIR
  ? path.resolve(process.env.WIREUP_INSTALLER_DIR)
  : path.join(ROOT, 'installer')
const updater = require('./updater.cjs')
// If a previous update staged a new app.asar, swap it in before loading any
// window. This is what lets the app update its own Electron shell without a
// second installer download.
const pendingShellUpdate = INSTALLER_MODE ? { applied: false } : updater.applyPendingShellUpdate()
if (pendingShellUpdate.applied) console.log('[wireup-updater] applied staged app shell update')
else if (pendingShellUpdate.error) console.warn(`[wireup-updater] ${pendingShellUpdate.error}`)
let installerUi = null
function installerUiModule() {
  if (!installerUi) installerUi = require(path.join(INSTALLER_DIR, 'installer-ipc.cjs'))
  return installerUi
}

let mainWindow = null
let localServer = null
let localPort = 0
let localBridges = null
let backendProcess = null
let backendExited = false
let backendExitCode = null
let backendStartError = null
let backendLog = []
let lastBackendHealth = null
let agentProcess = null
let agentExited = false
const AGENT_PORT = 4097

const BACKEND_START_ATTEMPTS = 90
const BACKEND_START_DELAY_MS = 1000

function isWindows() { return process.platform === 'win32' }

function pythonInVenv(venvDir) {
  return isWindows()
    ? path.join(venvDir, 'Scripts', 'python.exe')
    : path.join(venvDir, 'bin', 'python')
}

function installDir() {
  return process.env.WIREUP_INSTALL_DIR
    ? path.resolve(process.env.WIREUP_INSTALL_DIR)
    : (app.isPackaged ? path.dirname(ROOT) : ROOT)
}

// The backend can live in one of three layouts. Prefer the installer layout,
// then a bare electron-builder dist (backend source in resources/app with a
// venv under userData), then a plain checkout. The last resort is the system
// interpreter so `npm run electron` works after a normal `npm run backend`.
function backendLayouts() {
  const layouts = []
  if (process.env.WIREUP_INSTALL_DIR) {
    const dir = path.resolve(process.env.WIREUP_INSTALL_DIR)
    const venvDir = isWindows() ? path.join(dir, 'python-runtime') : path.join(dir, 'backend', '.venv')
    layouts.push({
      name: 'installed',
      python: isWindows() ? path.join(venvDir, 'python.exe') : pythonInVenv(venvDir),
      venvDir,
      cwd: path.join(dir, 'python'),
      pythonPath: path.join(dir, 'python'),
      requirements: path.join(dir, 'python', 'backend', 'requirements.txt'),
      wheels: path.join(dir, 'wheels'),
      bootstrap: !isWindows(),
    })
  }
  if (app.isPackaged) {
    const venvDir = path.join(app.getPath('userData'), 'backend-venv')
    layouts.push({
      name: 'packaged',
      python: pythonInVenv(venvDir),
      venvDir,
      cwd: ROOT,
      pythonPath: ROOT,
      requirements: path.join(ROOT, 'backend', 'requirements.txt'),
      wheels: path.join(ROOT, 'wheels'),
      bootstrap: true,
    })
  }
  const checkoutVenv = path.join(ROOT, '.venv')
  layouts.push({
    name: 'checkout',
    python: pythonInVenv(checkoutVenv),
    venvDir: checkoutVenv,
    cwd: ROOT,
    pythonPath: ROOT,
    requirements: path.join(ROOT, 'backend', 'requirements.txt'),
    wheels: path.join(ROOT, 'wheels'),
    // `npm run backend` owns the checkout venv. In dev we fall straight to
    // system Python instead of running a slow pip install on UI startup.
    bootstrap: false,
  })
  layouts.push({
    name: 'system',
    python: isWindows() ? 'python.exe' : 'python3',
    cwd: ROOT,
    pythonPath: ROOT,
    requirements: path.join(ROOT, 'backend', 'requirements.txt'),
    wheels: path.join(ROOT, 'wheels'),
    bare: true,
  })
  return layouts
}

// Create a missing venv from the shipped requirements (offline wheels when
// present, PyPI otherwise). This also repairs a half-finished install without
// asking the user to run a separate command.
function bootstrapBackendEnv(layout, log) {
  if (!layout.bootstrap || !layout.venvDir || !fs.existsSync(layout.requirements || '')) return false
  const systemPython = isWindows() ? 'python.exe' : 'python3'
  let result = spawnSync(systemPython, ['-m', 'venv', layout.venvDir], { windowsHide: true, encoding: 'utf8', timeout: 120000 })
  if (result.error || result.status !== 0) {
    log(`could not create venv at ${layout.venvDir}: ${result.stderr?.trim() || result.error?.message || result.status}`)
    return false
  }
  const useWheels = layout.wheels && fs.existsSync(layout.wheels)
  const args = useWheels
    ? ['-m', 'pip', 'install', '--no-index', '--find-links', layout.wheels, '-r', layout.requirements]
    : ['-m', 'pip', 'install', '-r', layout.requirements]
  result = spawnSync(layout.python, args, { windowsHide: true, encoding: 'utf8', timeout: 300000 })
  if (result.error || result.status !== 0) {
    log(`could not install backend requirements: ${result.stderr?.trim() || result.error?.message || result.status}`)
    return false
  }
  // The local agent shares this interpreter. Install its requirements too so a
  // bare dist does not start an agent that cannot import langgraph.
  const agentReqs = [
    path.join(layout.cwd || '', 'langgraph-agent', 'requirements.txt'),
    path.join(ROOT, 'langgraph-agent', 'requirements.txt'),
  ].find((file) => fs.existsSync(file))
  if (agentReqs) {
    const agentArgs = useWheels
      ? ['-m', 'pip', 'install', '--no-index', '--find-links', layout.wheels, '-r', agentReqs]
      : ['-m', 'pip', 'install', '-r', agentReqs]
    result = spawnSync(layout.python, agentArgs, { windowsHide: true, encoding: 'utf8', timeout: 300000 })
    if (result.error || result.status !== 0) {
      log(`could not install agent requirements: ${result.stderr?.trim() || result.error?.message || result.status}`)
    }
  }
  return fs.existsSync(layout.python)
}

function resolveBackendLayout(log) {
  const layouts = backendLayouts()
  // An existing venv wins: installed layout first, then bare dist, then checkout.
  const ready = layouts.find(l => !l.bare && fs.existsSync(l.python))
  if (ready) return ready
  // A missing venv is bootstrapped before the PATH fallback, otherwise a bare
  // dist would silently run against a system Python without the backend deps.
  for (const layout of layouts) {
    if (layout.bare || fs.existsSync(layout.python)) continue
    log(`creating backend environment for ${layout.name} at ${layout.venvDir}`)
    if (bootstrapBackendEnv(layout, log)) return layout
  }
  // Last resort: a system interpreter on PATH (dev checkouts with no venv).
  const system = layouts.find(l => l.bare)
  if (system && looksExecutable(system.python)) return system
  return system || layouts[layouts.length - 1]
}

function backendLogFile() {
  const dir = process.env.WIREUP_DATA_DIR
    ? path.resolve(process.env.WIREUP_DATA_DIR)
    : (app.isPackaged ? app.getPath('userData') : path.join(installDir(), 'logs'))
  return path.join(dir, 'backend.log')
}

// Start the backend as a hidden child of this Electron app, with no console
// window on Windows. stdout/stderr are captured to memory AND to a log file
// (backend.log) so a startup crash is always visible — the packaged app has no
// visible console, so without this the failure surfaces as a bare ECONNREFUSED.
// Returns the child handle.
function startBackend() {
  if (backendProcess && !backendProcess.killed && backendProcess.exitCode === null) {
    return backendProcess
  }
  backendExited = false
  backendExitCode = null
  backendLog = []
  const logFile = backendLogFile()
  try { fs.mkdirSync(path.dirname(logFile), { recursive: true }) } catch {}
  const appendLog = (line) => {
    backendLog.push(line)
    if (backendLog.length > 400) backendLog.shift()
    try { fs.appendFileSync(logFile, line + '\n') } catch {}
  }
  const logLine = (line) => { appendLog(line); console.log(`[wireup-mcp] ${line}`) }
  try { fs.writeFileSync(logFile, `[wireup-mcp] starting backend\n`) } catch {}

  const layout = resolveBackendLayout(logLine)
  const { python, cwd, pythonPath } = layout
  const interpreter = fs.existsSync(python) || looksExecutable(python) ? python : null
  backendStartError = null
  if (!interpreter) {
    backendStartError = `Backend interpreter not found (tried ${python})`
    logLine(backendStartError)
    return null
  }
  logLine(`starting backend ${interpreter} from ${layout.name} (cwd ${cwd}, port ${BACKEND_PORT})`)

  const child = spawn(interpreter, ['-m', 'backend.run'], {
    cwd,
    env: {
      ...process.env,
      WIREUP_PROD: IS_PROD ? '1' : (process.env.WIREUP_PROD || '0'),
      BACKEND_PORT: String(BACKEND_PORT),
      // Never leave a reloader child behind when this app quits.
      WIREUP_NO_RELOAD: '1',
      // Explicitly ensure the backend package is importable even if the
      // launcher env didn't carry PYTHONPATH through.
      PYTHONPATH: [pythonPath, process.env.PYTHONPATH].filter(Boolean).join(path.delimiter),
    },
    // No `detached` on Windows: `detached: true` with piped stdio is a known
    // reliability pitfall there and left the backend unreachable (ECONNREFUSED).
    // A plain hidden child mirrors the launcher's `start /B` that worked; the
    // backend lives for the app's lifetime and is stopped in before-quit.
    stdio: ['ignore', 'pipe', 'pipe'],
    windowsHide: true,
  })
  const capture = (stream, isErr) => {
    stream.setEncoding('utf8')
    let buf = ''
    stream.on('data', (chunk) => {
      buf = (buf + chunk).slice(-16384)
      const lines = buf.split(/\r?\n/)
      // Keep the trailing fragment (may be a partial line); log the rest as
      // complete lines. A Python traceback ends each line with \n, so logging
      // only the trailing fragment (the old behaviour) dropped every line.
      buf = lines.pop()
      for (const line of lines) {
        const t = line.trim()
        if (t) {
          appendLog(t)
          console[isErr ? 'warn' : 'log'](`[wireup-mcp] backend${isErr ? ' stderr' : ' stdout'}: ${t}`)
        }
      }
    })
    stream.on('end', () => {
      const t = buf.trim()
      if (t) {
        appendLog(t)
        console[isErr ? 'warn' : 'log'](`[wireup-mcp] backend${isErr ? ' stderr' : ' stdout'}: ${t}`)
      }
    })
  }
  capture(child.stdout, false)
  capture(child.stderr, true)
  child.on('error', (error) => {
    const msg = `failed to start backend: ${error?.message || error}`
    backendStartError = msg
    backendExited = true
    backendExitCode = -1
    if (backendProcess === child) backendProcess = null
    console.error(`[wireup-mcp] ${msg}`)
    appendLog(msg)
  })
  child.on('exit', (code) => {
    backendExited = true
    backendExitCode = code
    const msg = `[wireup-mcp] backend exited with code ${code}`
    console.warn(msg)
    appendLog(msg)
  })
  child.unref()
  backendProcess = child
  return child
}

// Where the local agent source lives. The installer stages it beside the
// backend under <install>/python/langgraph-agent; a bare electron-builder
// dist ships it inside resources/app.
function agentSourceDir() {
  const candidates = []
  if (process.env.WIREUP_INSTALL_DIR) {
    candidates.push(path.join(path.resolve(process.env.WIREUP_INSTALL_DIR), 'python', 'langgraph-agent'))
  }
  candidates.push(path.join(ROOT, 'langgraph-agent'))
  candidates.push(path.join(path.dirname(ROOT), 'python', 'langgraph-agent'))
  return candidates.find((dir) => fs.existsSync(path.join(dir, 'lgraph_agent', '__init__.py'))) || null
}

// A stable signing secret keeps local sessions valid across app restarts. The
// agent's default secret is random per process, which would log everyone out
// every launch.
function agentSecret() {
  if (process.env.AGENT_ADMIN_SECRET) return process.env.AGENT_ADMIN_SECRET
  const dataDir = process.env.WIREUP_DATA_DIR
    ? path.resolve(process.env.WIREUP_DATA_DIR)
    : app.getPath('userData')
  const file = path.join(dataDir, 'agent-secret.txt')
  try {
    const existing = fs.readFileSync(file, 'utf8').trim()
    if (existing.length >= 32) return existing
  } catch { /* create below */ }
  const value = require('crypto').randomBytes(32).toString('hex')
  try {
    fs.mkdirSync(dataDir, { recursive: true })
    fs.writeFileSync(file, value + '\n', { mode: 0o600 })
  } catch (error) {
    console.warn(`[wireup-agent] could not persist the session secret: ${error?.message || error}`)
  }
  return value
}

function startAgent() {
  if (agentProcess && !agentProcess.killed && agentProcess.exitCode === null) {
    return agentProcess
  }
  agentExited = false
  const logLine = (line) => console.log(`[wireup-agent] ${line}`)
  const source = agentSourceDir()
  if (!source) {
    logLine('skipping agent: langgraph-agent source was not found in this install')
    return null
  }

  // Use the same interpreter the backend uses. The installer adds the agent
  // requirements to that environment, so there is no second venv to manage.
  const layout = resolveBackendLayout(logLine)
  const agentPython = layout && layout.python
  if (!agentPython || (!fs.existsSync(agentPython) && !looksExecutable(agentPython))) {
    logLine(`skipping agent: no usable Python interpreter (${agentPython || 'none'})`)
    return null
  }

  const remoteAuthUrl = (process.env.REMOTE_AUTH_URL || 'https://wireup-agent.onrender.com').replace(/\/+$/, '')
  const projectsDir = process.env.WIREUP_PROJECTS_DIR || path.join(app.getPath('userData'), 'projects')
  logLine(`starting local LangGraph agent on 127.0.0.1:${AGENT_PORT} (python ${agentPython})`)

  const child = spawn(agentPython, ['-m', 'lgraph_agent'], {
    cwd: source,
    env: {
      ...process.env,
      PORT: String(AGENT_PORT),
      HOST: '127.0.0.1',
      // Local tools/backend; hosted service is only the account authority.
      WIREUP_MCP_URL: `http://127.0.0.1:${BACKEND_PORT}/api/mcp/http`,
      WIREUP_MCP_TOKEN: process.env.WIREUP_MCP_TOKEN || '',
      REMOTE_AUTH_URL: remoteAuthUrl,
      AGENT_ADMIN_SECRET: agentSecret(),
      AGENT_SESSION_HOURS: process.env.AGENT_SESSION_HOURS || '168',
      WORKSPACE: process.env.WORKSPACE || projectsDir,
      PYTHONPATH: [source, layout.pythonPath, process.env.PYTHONPATH].filter(Boolean).join(path.delimiter),
    },
    stdio: ['ignore', 'pipe', 'pipe'],
    windowsHide: true,
  })

  const captureAgent = (stream, isErr) => {
    stream.setEncoding('utf8')
    let buf = ''
    stream.on('data', (chunk) => {
      buf = (buf + chunk).slice(-16384)
      const lines = buf.split(/\r?\n/)
      buf = lines.pop()
      for (const line of lines) {
        const text = line.trim()
        if (text) console.log(`[wireup-agent] ${isErr ? 'err' : 'out'}: ${text}`)
      }
    })
  }
  captureAgent(child.stdout, false)
  captureAgent(child.stderr, true)

  child.on('error', (error) => {
    agentExited = true
    logLine(`failed to start: ${error?.message || error}`)
  })
  child.on('exit', (code) => {
    agentExited = true
    logLine(`exited with code ${code}`)
  })
  child.unref()
  agentProcess = child
  return child
}

function looksExecutable(candidate) {
  try {
    // A bare name like 'python.exe' resolves via PATH; check via which-like.
    const { execFileSync } = require('child_process')
    execFileSync(candidate, ['--version'], { stdio: 'ignore', timeout: 4000 })
    return true
  } catch {
    return false
  }
}

// Human-readable reason the backend isn't up. Reads the log file so the full
// backend output is available even if the in-memory buffer was reset.
function backendFailureDetail() {
  let fileLines = []
  try {
    fileLines = fs.readFileSync(backendLogFile(), 'utf8').split(/\r?\n/).map(l => l.trim()).filter(Boolean)
  } catch {}
  const lines = backendLog.slice(-15).concat(fileLines.slice(-15)).filter(Boolean)
  if (backendStartError) {
    return `${backendStartError}\n${lines.slice(-15).join('\n') || 'No further output.'}`
  }
  if (backendExited && backendExitCode !== null && backendExitCode !== 0) {
    return `Backend exited with code ${backendExitCode}.\n${lines.slice(-15).join('\n') || 'No output captured.'}`
  }
  return lines.length ? lines.slice(-15).join('\n') : 'The backend did not become reachable on the health endpoint.'
}

// Wait (without curl or extra windows) until the backend answers /api/health.
// Stops early if the backend process exits, so a crash isn't hidden behind a
// full 90s of ECONNREFUSED.
async function waitForBackend(timeoutMs = BACKEND_START_ATTEMPTS * BACKEND_START_DELAY_MS) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    if (backendExited) {
      return { up: false, port: BACKEND_PORT, status: null, detail: backendFailureDetail() }
    }
    const health = await probeBackend(1500)
    if (health.up) return health
    await new Promise((resolve) => setTimeout(resolve, BACKEND_START_DELAY_MS))
  }
  const health = await probeBackend(1500)
  if (!health.up) health.detail = `${health.detail}\n${backendFailureDetail()}`
  return health
}

const HOP_BY_HOP = new Set([
  'connection',
  'keep-alive',
  'proxy-authenticate',
  'proxy-authorization',
  'te',
  'trailer',
  'transfer-encoding',
  'upgrade',
])

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.map': 'application/json; charset=utf-8',
  '.wasm': 'application/wasm',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.gif': 'image/gif',
  '.webp': 'image/webp',
  '.ico': 'image/x-icon',
  '.woff': 'font/woff',
  '.woff2': 'font/woff2',
  '.ttf': 'font/ttf',
  '.uf2': 'application/octet-stream',
  '.bin': 'application/octet-stream',
  '.txt': 'text/plain; charset=utf-8',
  '.xml': 'application/xml; charset=utf-8',
}

function parsePort(raw) {
  const value = Number(raw)
  return Number.isInteger(value) && value > 0 && value <= 65535 ? value : 8000
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  })[ch])
}

function backendPath(req) {
  try {
    const url = new URL(req.url, `http://${HOST}`)
    return `${url.pathname}${url.search}`
  } catch {
    return req.url
  }
}

function backendHeaders(headers, includeUpgrade) {
  const out = {}
  for (const [key, value] of Object.entries(headers || {})) {
    const lower = key.toLowerCase()
    if (lower === 'host') continue
    if (!includeUpgrade && HOP_BY_HOP.has(lower)) continue
    out[key] = value
  }
  out.host = `${HOST}:${BACKEND_PORT}`
  return out
}

/** Health is a real HTTP probe, not just "a socket is listening". */
function probeBackend(timeoutMs = 5000) {
  return new Promise((resolve) => {
    let settled = false
    const finish = (value) => {
      if (settled) return
      settled = true
      resolve(value)
    }
    const req = http.get({
      host: HOST,
      port: BACKEND_PORT,
      path: '/api/health',
      timeout: timeoutMs,
      headers: { accept: 'application/json' },
    }, (res) => {
      let body = ''
      res.setEncoding('utf8')
      res.on('data', (chunk) => {
        if (body.length < 2048) body += chunk.slice(0, 2048 - body.length)
      })
      res.on('end', () => {
        const status = res.statusCode || 0
        finish({
          up: status >= 200 && status < 300,
          port: BACKEND_PORT,
          status,
          detail: body.trim().slice(0, 180) || `HTTP ${status}`,
        })
      })
      res.on('error', () => finish({ up: false, port: BACKEND_PORT, status: res.statusCode || 0, detail: 'Health response was interrupted.' }))
    })
    req.on('timeout', () => {
      req.destroy()
      finish({ up: false, port: BACKEND_PORT, status: null, detail: `Timed out after ${timeoutMs} ms.` })
    })
    req.on('error', (error) => {
      finish({ up: false, port: BACKEND_PORT, status: null, detail: error?.message || 'Connection failed.' })
    })
  })
}

function proxyHttpRequest(req, res) {
  const upstream = http.request({
    host: HOST,
    port: BACKEND_PORT,
    method: req.method,
    path: backendPath(req),
    headers: backendHeaders(req.headers, false),
  }, (upstreamRes) => {
    res.statusCode = upstreamRes.statusCode || 502
    res.statusMessage = upstreamRes.statusMessage || ''
    for (let i = 0; i < upstreamRes.rawHeaders.length; i += 2) {
      const key = upstreamRes.rawHeaders[i]
      const value = upstreamRes.rawHeaders[i + 1]
      if (HOP_BY_HOP.has(key.toLowerCase())) continue
      if (key.toLowerCase() === 'set-cookie') {
        const previous = res.getHeader(key)
        res.setHeader(key, previous ? [].concat(previous, value) : value)
      } else {
        res.setHeader(key, value)
      }
    }
    upstreamRes.pipe(res)
  })

  upstream.on('error', (error) => {
    if (res.headersSent || res.writableEnded) {
      res.destroy()
      return
    }
    const body = JSON.stringify({
      error: 'wireup-mcp backend is unavailable',
      port: BACKEND_PORT,
      detail: error?.message || 'Connection failed.',
    })
    res.statusCode = 502
    res.setHeader('Content-Type', 'application/json; charset=utf-8')
    res.setHeader('Cache-Control', 'no-store')
    res.setHeader('Content-Length', Buffer.byteLength(body))
    res.end(body)
  })

  req.on('aborted', () => upstream.destroy())
  res.on('close', () => { if (!res.writableEnded) upstream.destroy() })
  req.pipe(upstream)
}

function writeUpstreamResponseToSocket(socket, upstreamRes) {
  if (socket.destroyed) return
  let head = `HTTP/1.1 ${upstreamRes.statusCode || 502} ${upstreamRes.statusMessage || ''}\r\n`
  for (let i = 0; i < upstreamRes.rawHeaders.length; i += 2) {
    const key = upstreamRes.rawHeaders[i]
    if (HOP_BY_HOP.has(key.toLowerCase())) continue
    if (key.toLowerCase() === 'content-length') continue
    head += `${key}: ${upstreamRes.rawHeaders[i + 1]}\r\n`
  }
  socket.write(`${head}\r\n`)
  upstreamRes.pipe(socket)
}

function proxyUpgrade(req, socket, head) {
  socket.pause()
  const upstream = http.request({
    host: HOST,
    port: BACKEND_PORT,
    method: req.method,
    path: backendPath(req),
    headers: backendHeaders(req.headers, true),
  })

  upstream.on('upgrade', (upstreamRes, upstreamSocket, upstreamHead) => {
    if (socket.destroyed) {
      upstreamSocket.destroy()
      return
    }
    let response = `HTTP/1.1 ${upstreamRes.statusCode || 101} ${upstreamRes.statusMessage || 'Switching Protocols'}\r\n`
    for (let i = 0; i < upstreamRes.rawHeaders.length; i += 2) {
      const key = upstreamRes.rawHeaders[i]
      const lower = key.toLowerCase()
      if (lower === 'content-length' || lower === 'transfer-encoding') continue
      response += `${key}: ${upstreamRes.rawHeaders[i + 1]}\r\n`
    }
    socket.write(`${response}\r\n`)
    if (upstreamHead?.length) socket.write(upstreamHead)
    if (head?.length) upstreamSocket.write(head)
    socket.resume()
    upstreamSocket.pipe(socket)
    socket.pipe(upstreamSocket)

    socket.on('error', () => upstreamSocket.destroy())
    upstreamSocket.on('error', () => socket.destroy())
    socket.on('close', () => upstreamSocket.destroy())
    upstreamSocket.on('close', () => socket.destroy())
  })

  upstream.on('response', (upstreamRes) => writeUpstreamResponseToSocket(socket, upstreamRes))
  upstream.on('error', () => {
    if (socket.destroyed) return
    const body = JSON.stringify({ error: 'wireup-mcp backend is unavailable', port: BACKEND_PORT })
    socket.end([
      'HTTP/1.1 502 Bad Gateway',
      'Content-Type: application/json; charset=utf-8',
      `Content-Length: ${Buffer.byteLength(body)}`,
      'Connection: close',
      '',
      body,
    ].join('\r\n'))
  })
  socket.once('error', () => upstream.destroy())

  if (head?.length) upstream.write(head)
  upstream.end()
}

function serveFile(filePath, res) {
  let stat
  try {
    stat = fs.statSync(filePath)
  } catch {
    return false
  }
  if (!stat.isFile()) return false
  res.statusCode = 200
  res.setHeader('Content-Type', MIME[path.extname(filePath).toLowerCase()] || 'application/octet-stream')
  res.setHeader('Content-Length', stat.size)
  res.setHeader('Cache-Control', path.basename(filePath) === 'index.html' ? 'no-store' : 'public, max-age=3600')
  res.setHeader('X-Content-Type-Options', 'nosniff')
  fs.createReadStream(filePath).pipe(res)
  return true
}

function errorPageHtml(health) {
  const detail = health.detail ? escapeHtml(health.detail) : 'The health endpoint did not answer.'
  const logFile = escapeHtml(backendLogFile())
  return `<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Backend unavailable · WireUp MCP</title>
<style>
  body { margin:0; min-height:100vh; display:grid; place-items:center; background:#0b0d12; color:#e6e8ee; font:15px/1.6 system-ui,sans-serif; }
  main { max-width:680px; padding:32px; }
  h1 { font-size:22px; margin:0 0 12px; }
  code { color:#8ab4ff; }
  pre { white-space:pre-wrap; word-break:break-word; padding:12px; border-radius:8px; background:#151924; color:#b9c2d0; }
  .hint { color:#8a93a6; font-size:13px; margin-top:10px; }
  button { margin-top:12px; padding:9px 16px; border:0; border-radius:8px; background:#3b6fe0; color:#fff; cursor:pointer; font:inherit; }
  button:disabled { opacity:.6; cursor:default; }
</style></head><body><main>
  <h1>Backend is unavailable</h1>
  <p>WireUp MCP needs its local backend at <code>${HOST}:${BACKEND_PORT}</code>. The app tried to start it automatically but it did not come up.</p>
  <pre id="detail">${detail}</pre>
  <p class="hint">Full backend log: <code>${logFile}</code></p>
  <pre id="status"></pre>
  <button id="retry" type="button">Retry</button>
<script>
  const button = document.getElementById('retry')
  button.addEventListener('click', async () => {
    button.disabled = true
    button.textContent = 'Checking…'
    try {
      const health = await window.wireupDesktop?.health?.()
      if (health?.backend?.up) {
        window.location.replace('/')
        return
      }
      document.getElementById('status').textContent = health?.backend?.detail || 'Still unavailable.'
    } catch (error) {
      document.getElementById('status').textContent = String(error)
    }
    button.disabled = false
    button.textContent = 'Retry'
  })
</script></main></body></html>`
}

async function sendErrorPage(res, health) {
  const body = errorPageHtml(health || await probeBackend())
  res.statusCode = 503
  res.setHeader('Content-Type', 'text/html; charset=utf-8')
  res.setHeader('Cache-Control', 'no-store')
  res.setHeader('Referrer-Policy', 'no-referrer')
  res.setHeader('X-Content-Type-Options', 'nosniff')
  res.setHeader('Content-Length', Buffer.byteLength(body))
  res.end(body)
}

async function handleRequest(req, res) {
  let pathname
  try {
    pathname = decodeURIComponent(new URL(req.url, `http://${HOST}`).pathname)
  } catch {
    res.statusCode = 400
    res.end('Bad request.')
    return
  }

  if (pathname === '/__wireup_backend_down') {
    await sendErrorPage(res, lastBackendHealth)
    return
  }
  // These paths are served by Vite plugins in browser dev. Never proxy them
  // to FastAPI: the backend does not implement them, and the panels would be
  // dead in the installed app.
  if (localBridges && await localBridges.handleRequest(req, res, pathname)) return
  if (pathname === '/api' || pathname.startsWith('/api/')) {
    proxyHttpRequest(req, res)
    return
  }
  if (req.method !== 'GET' && req.method !== 'HEAD') {
    res.statusCode = 405
    res.setHeader('Allow', 'GET, HEAD')
    res.end('Method not allowed.')
    return
  }

  const target = path.resolve(DIST_DIR, `.${pathname === '/' ? '/index.html' : pathname}`)
  if (target !== DIST_DIR && !target.startsWith(DIST_DIR + path.sep)) {
    res.statusCode = 403
    res.end('Forbidden.')
    return
  }
  if (serveFile(target, res)) return
  // BrowserRouter history fallback: real routes have no file extensions.
  if (!path.extname(pathname) && serveFile(path.join(DIST_DIR, 'index.html'), res)) return
  res.statusCode = 404
  res.setHeader('Content-Type', 'text/plain; charset=utf-8')
  res.end('Not found.')
}

function startLocalServer() {
  return new Promise((resolve, reject) => {
    if (!localBridges) {
      localBridges = createLocalBridges({
        rootDir: ROOT,
        log: (line) => console.log(`[wireup-mcp] ${line}`),
      })
    }
    const server = http.createServer((req, res) => {
      handleRequest(req, res).catch((error) => {
        if (res.headersSent || res.writableEnded) return
        res.statusCode = 500
        res.setHeader('Content-Type', 'text/plain; charset=utf-8')
        res.end(`Local server error: ${error?.message || 'unknown error'}`)
      })
    })
    server.on('upgrade', (req, socket, head) => {
      let pathname
      try {
        pathname = new URL(req.url, `http://${HOST}`).pathname
      } catch {
        pathname = req.url || '/'
      }
      if (localBridges && localBridges.handleUpgrade(req, socket, head, pathname)) return
      proxyUpgrade(req, socket, head)
    })
    server.once('error', reject)
    // Port 0: the OS picks a free loopback port. No LAN exposure, no collisions.
    server.listen(0, HOST, () => {
      const address = server.address()
      localPort = typeof address === 'object' && address ? address.port : 0
      localServer = server
      resolve(localPort)
    })
  })
}

function isTrustedSender(event) {
  const raw = event?.senderFrame?.url || event?.sender?.getURL?.() || ''
  if (!raw) return false
  try {
    const url = new URL(raw)
    return (url.protocol === 'http:' || url.protocol === 'https:')
      && (url.hostname === HOST || url.hostname === 'localhost')
  } catch {
    return false
  }
}

function loadDevWindow(win) {
  const url = process.env.VITE_DEV_SERVER_URL || 'http://127.0.0.1:5173'
  let attempts = 0
  const load = () => {
    if (win.isDestroyed()) return
    win.loadURL(url).catch((error) => {
      if (win.isDestroyed()) return
      attempts += 1
      if (attempts < 30) setTimeout(load, 1000)
      else console.error(`[wireup-mcp] dev server ${url} never became reachable:`, error?.message || error)
    })
  }
  load()
}

// Reuse an already-running backend when present; otherwise start one and wait
// for a real HTTP health answer. The timeout is short in dev so a broken
// backend never holds the Vite UI hostage.
async function ensureBackend(timeoutMs) {
  let health = await probeBackend(1500)
  if (health.up) return health
  console.warn(`[wireup-mcp] backend at ${HOST}:${BACKEND_PORT} is down (${health.detail}); starting it…`)
  startBackend()
  startAgent()
  health = await waitForBackend(timeoutMs)
  return health
}

async function createWindow() {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.show()
    mainWindow.focus()
    return mainWindow
  }

  const icon = path.join(ROOT, 'frontend', 'public', 'wireup-logo.png')
  mainWindow = new BrowserWindow({
    width: 1440,
    height: 920,
    title: 'WireUp MCP',
    backgroundColor: '#0b0d12',
    icon: fs.existsSync(icon) ? icon : undefined,
    webPreferences: {
      preload: path.join(__dirname, 'preload.cjs'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  })

  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    try {
      const parsed = new URL(url)
      if (parsed.origin === AGENT_ORIGIN && parsed.pathname === '/login') {
        const signIn = new BrowserWindow({
          width: 480,
          height: 640,
          parent: mainWindow,
          autoHideMenuBar: true,
          webPreferences: {
            contextIsolation: true,
            nodeIntegration: false,
            sandbox: true,
          },
        })
        signIn.loadURL(url)
        return { action: 'deny' }
      }
    } catch { /* fall through to the external-browser default */ }
    if (/^https?:\/\//i.test(url)) shell.openExternal(url).catch(() => {})
    return { action: 'deny' }
  })

  // Both dev and packaged modes now ensure a backend: dev uses the checkout
  // venv (or system Python), packaged modes use the installer/bundled layout.
  const health = await ensureBackend(IS_PROD ? undefined : 20000)
  // The agent is independent of how the backend came up: start it even when an
  // already-running backend made ensureBackend return early.
  startAgent()
  if (!health.up) {
    // Keep the detailed failure (backend stderr / exit reason) so the error
    // page can show the real cause instead of a bare ECONNREFUSED.
    lastBackendHealth = health
    console.warn(`[wireup-mcp] backend still unavailable after startup wait: ${health.detail}`)
  }

  if (!IS_PROD) {
    // Dev must never sit on a dead backend for the full production timeout.
    // The Vite UI still loads; the warning above explains why API calls fail.
    if (!health.up) console.warn('[wireup-mcp] dev mode: loading the Vite UI anyway without a healthy backend.')
    loadDevWindow(mainWindow)
    return mainWindow
  }
  await startLocalServer()
  if (!mainWindow.isDestroyed()) {
    const origin = `http://${HOST}:${localPort}`
    const url = health.up ? `${origin}/` : `${origin}/__wireup_backend_down?status=${health.status ?? 0}`
    mainWindow.loadURL(url).catch((error) => {
      console.error('[wireup-mcp] could not load the desktop window:', error?.message || error)
    })
  }
  return mainWindow
}

// Stop only processes this window started. Updating source files while the
// backend/agent still hold them open is the main failure mode on Windows.
function stopLocalProcesses() {
  for (const child of [backendProcess, agentProcess]) {
    if (child && !child.killed && child.exitCode === null) {
      try { child.kill() } catch { /* already gone */ }
    }
  }
  return new Promise((resolve) => setTimeout(resolve, 700))
}

function restartLocalProcesses() {
  startBackend()
  startAgent()
}

ipcMain.handle('desktop:health', async (event) => {
  if (!isTrustedSender(event)) return { backend: { up: false, port: BACKEND_PORT } }
  let health = await probeBackend(1500)
  // Self-heal: if the backend died after startup, restart it and re-check once
  // so the app recovers instead of staying stuck on "backend unavailable".
  if (!health.up) {
    console.warn(`[wireup-mcp] health check found backend down (${health.detail}); restarting…`)
    startBackend()
    health = await waitForBackend(20000)
  }
  return {
    appVersion: app.getVersion(),
    electron: process.versions.electron,
    node: process.version,
    platform: `${process.platform}/${process.arch}`,
    isPackaged: app.isPackaged,
    mode: IS_PROD ? 'production' : 'development',
    backend: health,
    desktopServer: localServer ? { up: true, port: localPort } : null,
  }
})

ipcMain.handle('desktop:open-external', async (event, url) => {
  if (!isTrustedSender(event)) return { ok: false, error: 'Untrusted origin.' }
  const value = String(url || '')
  if (!/^https?:\/\//i.test(value)) return { ok: false, error: 'Only http(s) URLs are allowed.' }
  await shell.openExternal(value)
  return { ok: true }
})

ipcMain.handle('desktop:update:check', async (event) => {
  if (!isTrustedSender(event) || INSTALLER_MODE) {
    return { ok: false, error: 'Updates are only available from the installed app.' }
  }
  return updater.checkForUpdate()
})

ipcMain.handle('desktop:update:apply', async (event) => {
  if (!isTrustedSender(event) || INSTALLER_MODE) {
    return { ok: false, error: 'Updates are only available from the installed app.' }
  }
  let stopped = false
  try {
    const layout = resolveBackendLayout(() => {})
    const result = await updater.applyUpdate({
      python: layout?.python,
      stopServices: async () => {
        await stopLocalProcesses()
        stopped = true
      },
      restartServices: restartLocalProcesses,
    })
    if (result.ok) updater.scheduleRelaunch()
    else if (stopped) restartLocalProcesses()
    return result
  } catch (error) {
    if (stopped) restartLocalProcesses()
    console.error(`[wireup-updater] update failed: ${error?.message || error}`)
    return { ok: false, error: error?.message || String(error) }
  }
})

// One normal app instance owns the local backend. Without this, a second
// launch can reuse the first instance's backend, then the first instance quits
// and kills it — leaving the second window with ECONNREFUSED on port 8000.
const hasSingleInstanceLock = app.requestSingleInstanceLock()

if (!hasSingleInstanceLock) {
  app.quit()
} else {
  app.on('second-instance', () => {
    if (INSTALLER_MODE) {
      installerUiModule().createWindow(INSTALLER_DIR)
      return
    }
    if (mainWindow && !mainWindow.isDestroyed()) {
      if (mainWindow.isMinimized()) mainWindow.restore()
      mainWindow.focus()
      return
    }
    createWindow().catch((error) => {
      console.error('[wireup-mcp] could not restore window:', error)
    })
  })

  app.whenReady().then(async () => {
    if (INSTALLER_MODE) {
      const ui = installerUiModule()
      ui.register()
      ui.createWindow(INSTALLER_DIR)
      return
    }
    await createWindow()
  }).catch((error) => {
    console.error('[wireup-mcp] startup failed:', error)
  })
}

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit()
})

app.on('activate', () => {
  if (INSTALLER_MODE) {
    installerUiModule().createWindow(INSTALLER_DIR)
    return
  }
  createWindow().catch((error) => console.error('[wireup-mcp] could not restore window:', error))
})

app.on('before-quit', () => {
  if (localServer) {
    localServer.close()
    localServer = null
  }
  // Stop any local bridge worker/socket we started (Wi-Fi bridge, Android
  // signaling) so a clean quit does not leave an orphan behind.
  if (localBridges) {
    localBridges.close()
    localBridges = null
  }
  // Stop the backend we started so a clean quit does not leave an orphan
  // process behind. Best-effort; a crashed app leaves it running and the next
  // launch reuses or restarts it.
  if (backendProcess && !backendProcess.killed) {
    try {
      backendProcess.kill()
    } catch {
      // Already exited.
    }
  }
  if (agentProcess && !agentProcess.killed) {
    try {
      agentProcess.kill()
    } catch {
      // Already exited.
    }
  }
})
