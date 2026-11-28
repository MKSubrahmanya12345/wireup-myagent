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
const { spawn } = require('child_process')
const fs = require('fs')
const http = require('http')
const path = require('path')

const HOST = '127.0.0.1'
const ROOT = app.isPackaged ? path.join(process.resourcesPath, 'app') : path.join(__dirname, '..')
const IS_PROD = app.isPackaged || process.env.WIREUP_PROD === '1'
const BACKEND_PORT = parsePort(process.env.BACKEND_PORT)
const DIST_DIR = process.env.WIREUP_DIST_DIR
  ? path.resolve(process.env.WIREUP_DIST_DIR)
  : path.join(ROOT, 'frontend', 'dist')

let mainWindow = null
let localServer = null
let localPort = 0
let backendProcess = null
let backendExited = false
let backendExitCode = null
let backendStartError = null
let backendLog = []
let lastBackendHealth = null

const BACKEND_START_ATTEMPTS = 90
const BACKEND_START_DELAY_MS = 1000

// Locate the backend interpreter and its working directory from the install
// layout the launcher wrote into env.cmd/env.sh (WIREUP_INSTALL_DIR).
function backendLaunch() {
  const installDir = process.env.WIREUP_INSTALL_DIR
    ? path.resolve(process.env.WIREUP_INSTALL_DIR)
    : path.join(app.getAppPath(), '..')
  const isWindows = process.platform === 'win32'
  const python = isWindows
    ? path.join(installDir, 'python-runtime', 'python.exe')
    : path.join(installDir, 'backend', '.venv', 'bin', 'python')
  const cwd = path.join(installDir, 'python')
  return { installDir, python, cwd }
}

function backendLogFile() {
  const dir = process.env.WIREUP_DATA_DIR
    ? path.resolve(process.env.WIREUP_DATA_DIR)
    : path.join(backendLaunch().installDir, 'logs')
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
  const { installDir, python, cwd } = backendLaunch()
  const logFile = backendLogFile()
  try { fs.mkdirSync(path.dirname(logFile), { recursive: true }) } catch {}
  try { fs.writeFileSync(logFile, `[wireup-mcp] starting backend ${python} (cwd ${cwd}, port ${BACKEND_PORT})\n`) } catch {}
  console.log(`[wireup-mcp] starting backend: ${python} (cwd ${cwd}, port ${BACKEND_PORT})`)

  // Fallback chain: bundled interpreter first, then the launcher env, then PATH.
  const candidates = [python]
  if (process.env.PYTHON) candidates.push(process.env.PYTHON)
  candidates.push(isWindows() ? 'python.exe' : 'python3')
  const chosen = candidates.find((candidate) => candidate === python || (candidate !== python && looksExecutable(candidate)))
  const interpreter = chosen || python
  backendStartError = null
  if (!fs.existsSync(interpreter)) {
    backendStartError = `Backend interpreter not found at ${interpreter}`
    console.warn(`[wireup-mcp] ${backendStartError}`)
    try { fs.appendFileSync(logFile, `[wireup-mcp] ${backendStartError}\n`) } catch {}
    return null
  }

  const child = spawn(interpreter, ['-m', 'backend.run'], {
    cwd,
    env: {
      ...process.env,
      WIREUP_PROD: '1',
      BACKEND_PORT: String(BACKEND_PORT),
      // Explicitly ensure the backend package is importable even if the
      // launcher env didn't carry PYTHONPATH through.
      PYTHONPATH: [process.env.PYTHONPATH, path.join(installDir, 'python')].filter(Boolean).join(path.delimiter),
    },
    // No `detached` on Windows: `detached: true` with piped stdio is a known
    // reliability pitfall there and left the backend unreachable (ECONNREFUSED).
    // A plain hidden child mirrors the launcher's `start /B` that worked; the
    // backend lives for the app's lifetime and is stopped in before-quit.
    stdio: ['ignore', 'pipe', 'pipe'],
    windowsHide: true,
  })
  const appendLog = (line) => {
    backendLog.push(line)
    if (backendLog.length > 400) backendLog.shift()
    try { fs.appendFileSync(logFile, line + '\n') } catch {}
  }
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
    const msg = `[wireup-mcp] failed to start backend: ${error?.message || error}`
    console.error(msg)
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

function isWindows() { return process.platform === 'win32' }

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
    if (backendExited && backendExitCode !== null && backendExitCode !== 0) {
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
    const server = http.createServer((req, res) => {
      handleRequest(req, res).catch((error) => {
        if (res.headersSent || res.writableEnded) return
        res.statusCode = 500
        res.setHeader('Content-Type', 'text/plain; charset=utf-8')
        res.end(`Local server error: ${error?.message || 'unknown error'}`)
      })
    })
    server.on('upgrade', proxyUpgrade)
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
    if (/^https?:\/\//i.test(url)) shell.openExternal(url).catch(() => {})
    return { action: 'deny' }
  })

  if (!IS_PROD) {
    loadDevWindow(mainWindow)
    return mainWindow
  }

  // Ensure the backend is up: if it isn't already answering, start it here
  // (hidden, as a child of this app) and wait for /api/health before showing
  // the window — so the user never lands on "backend unavailable".
  let health = await probeBackend(1500)
  if (!health.up) {
    console.warn(`[wireup-mcp] backend at ${HOST}:${BACKEND_PORT} is down (${health.detail}); starting it…`)
    startBackend()
    health = await waitForBackend()
  }
  if (!health.up) {
    // Keep the detailed failure (backend stderr / exit reason) so the error
    // page can show the real cause instead of a bare ECONNREFUSED.
    lastBackendHealth = health
    console.warn(`[wireup-mcp] backend still unavailable after startup wait: ${health.detail}`)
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

app.whenReady().then(() => createWindow()).catch((error) => {
  console.error('[wireup-mcp] startup failed:', error)
})

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit()
})

app.on('activate', () => {
  createWindow().catch((error) => console.error('[wireup-mcp] could not restore window:', error))
})

app.on('before-quit', () => {
  if (localServer) {
    localServer.close()
    localServer = null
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
})
