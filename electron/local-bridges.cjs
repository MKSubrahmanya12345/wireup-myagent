'use strict'

/**
 * Packaged-mode equivalents of the Vite dev-only local bridges.
 *
 * Browser dev gets `/api/esp-wifi-bridge/*`, `/esp-wifi-bridge`,
 * `/api/android-bridge/*` and `/android-bridge/session` from plugins in
 * frontend/vite.config.ts. Those plugins are not present in a built SPA, so
 * without this module the installed Electron app proxies those paths to the
 * FastAPI backend (which does not implement them) and the corresponding UI
 * panels silently stop working.
 *
 * This module is intentionally used only by electron/main.cjs's loopback
 * server. Dev keeps using the Vite plugins verbatim; both implementations
 * speak the same HTTP/WebSocket contract so the installed app behaves like the
 * browser app.
 */

const net = require('net')
const os = require('os')
const path = require('path')
const { spawn } = require('child_process')
const { WebSocket, WebSocketServer } = require('ws')

const ESP_STATUS = '/api/esp-wifi-bridge/status'
const ESP_START = '/api/esp-wifi-bridge/start'
const ESP_SOCKET = '/esp-wifi-bridge'

const ANDROID_STATUS = '/api/android-bridge/status'
const ANDROID_INPUT = '/api/android-bridge/input'
const ANDROID_SCREENSHOT = '/api/android-bridge/screenshot'
const ANDROID_SESSION = '/android-bridge/session'

const MAX_FRAME = 9216
const DIRECTIONS = new Set(['UP', 'DOWN', 'LEFT', 'RIGHT', 'OK'])

function payloadBuffer(data) {
  if (Buffer.isBuffer(data)) return data
  if (Array.isArray(data)) return Buffer.concat(data.map(part => Buffer.from(part)))
  if (data instanceof ArrayBuffer) return Buffer.from(data)
  return null
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = []
    req.on('data', chunk => chunks.push(Buffer.from(chunk)))
    req.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')))
    req.on('error', reject)
  })
}

function sendJson(res, value, status = 200) {
  const body = JSON.stringify(value)
  res.statusCode = status
  res.setHeader('Content-Type', 'application/json; charset=utf-8')
  res.setHeader('Cache-Control', 'no-store')
  res.setHeader('Content-Length', Buffer.byteLength(body))
  res.end(body)
}

/** Ethernet frames on the wire are length-prefixed to survive TCP streaming. */
function framePacket(frame) {
  const packet = Buffer.allocUnsafe(4 + frame.length)
  packet.writeUInt32BE(frame.length, 0)
  frame.copy(packet, 4)
  return packet
}

function createEspWifiBridge({ rootDir, log = () => {} }) {
  const host = process.env.ESP_WIFI_BRIDGE_HOST || '127.0.0.1'
  const port = Number(process.env.ESP_WIFI_BRIDGE_PORT || 8787)
  const tap = process.env.ESP_WIFI_BRIDGE_TAP || 'tap-wireup'
  const cidr = process.env.ESP_WIFI_BRIDGE_NET || '10.13.37.0/24'
  const gateway = process.env.ESP_WIFI_BRIDGE_GATEWAY || '10.13.37.2'
  const dns = process.env.ESP_WIFI_BRIDGE_DNS || '10.13.37.3'
  const guest = process.env.ESP_WIFI_BRIDGE_GUEST || '10.13.37.15'
  const script = path.resolve(rootDir, 'frontend', 'scripts', 'esp-wifi-bridge-user.py')
  const python = process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3')
  const unshare = process.env.ESP_WIFI_BRIDGE_UNSHARE || 'unshare'
  const slirpBinary = process.env.ESP_WIFI_BRIDGE_SLIRP || 'slirp4netns'

  let local = null
  let starting = null
  let lastError = ''
  const wss = new WebSocketServer({ noServer: true })

  const bridgeStatus = (online, mode, message) => ({
    relay: online ? 'online' : 'offline',
    mode,
    message,
    host,
    port,
    tap,
  })

  const probeRelay = () => new Promise((resolve) => {
    const socket = net.connect(port, host)
    let settled = false
    const finish = (online) => {
      if (settled) return
      settled = true
      socket.destroy()
      resolve(online)
    }
    socket.setTimeout(800)
    socket.once('connect', () => finish(true))
    socket.once('timeout', () => finish(false))
    socket.once('error', () => finish(false))
  })

  const stopLocalBridge = () => {
    const value = local
    local = null
    if (!value) return
    value.child.kill('SIGTERM')
    value.slirp?.kill('SIGTERM')
    for (const client of value.clients) {
      if (client.readyState === WebSocket.OPEN) client.close(1001, 'Local Wi-Fi bridge stopped.')
    }
  }

  /** Start an unprivileged TAP + slirp4netns NAT bridge with no sudo prompt. */
  const startLocalBridge = () => {
    if (local) return Promise.resolve(true)
    if (starting) return starting
    lastError = ''
    starting = new Promise((resolve) => {
      const child = spawn(unshare, ['--user', '--map-root-user', '--net', python, '-u', script], {
        stdio: ['pipe', 'pipe', 'pipe'],
        env: {
          ...process.env,
          ESP_WIFI_BRIDGE_TAP: tap,
          ESP_WIFI_BRIDGE_NET: cidr,
          ESP_WIFI_BRIDGE_GATEWAY: gateway,
          ESP_WIFI_BRIDGE_DNS: dns,
          ESP_WIFI_BRIDGE_GUEST: guest,
        },
      })
      let stderr = ''
      let inbound = Buffer.alloc(0)
      let settled = false
      let slirp = null

      const finish = (ok, error) => {
        if (settled) return
        settled = true
        clearTimeout(timer)
        if (!ok) {
          lastError = error || 'The local Wi-Fi bridge could not start.'
          log(lastError)
          child.kill('SIGTERM')
          slirp?.kill('SIGTERM')
          starting = null
          resolve(false)
          return
        }
        local = { child, slirp, clients: new Set() }
        child.once('exit', () => { if (local?.child === child) stopLocalBridge() })
        slirp?.once('exit', () => { if (local?.child === child) stopLocalBridge() })
        starting = null
        resolve(true)
      }

      const timer = setTimeout(() => finish(false, `Timed out waiting for ${tap}. ${stderr.slice(-300)}`), 12000)
      child.stderr?.on('data', (chunk) => {
        stderr += chunk.toString()
        if (stderr.includes('BRIDGE_READY')) finish(true)
        else if (stderr.includes('BRIDGE_ERROR')) finish(false, stderr.split('\n').find(line => line.includes('BRIDGE_ERROR')))
      })
      child.on('error', error => finish(false, error.message))
      child.on('exit', code => { if (!settled) finish(false, `Bridge worker exited (${code}). ${stderr.slice(-300)}`) })
      child.stdout?.on('data', (chunk) => {
        inbound = Buffer.concat([inbound, chunk])
        while (inbound.length >= 4) {
          const length = inbound.readUInt32BE(0)
          if (length < 14 || length > MAX_FRAME) { inbound = Buffer.alloc(0); return }
          if (inbound.length < 4 + length) return
          const frame = inbound.subarray(4, 4 + length)
          inbound = inbound.subarray(4 + length)
          for (const client of local?.clients ?? []) {
            if (client.readyState === WebSocket.OPEN) client.send(frame)
          }
        }
      })

      if (!child.pid) {
        finish(false, 'Could not start the unprivileged bridge worker.')
        return
      }
      slirp = spawn(slirpBinary, ['--configure', `--cidr=${cidr}`, '--mtu=1500', String(child.pid), tap], {
        stdio: ['ignore', 'ignore', 'pipe'],
      })
      slirp.stderr?.on('data', chunk => { stderr += chunk.toString() })
      slirp.on('error', error => finish(false, `slirp4netns failed: ${error.message}`))
      slirp.on('exit', (code, signalName) => {
        if (!settled && signalName !== 'SIGTERM') {
          finish(false, `slirp4netns exited (${code ?? signalName}). ${stderr.slice(-300)}`)
        }
      })
    })
    return starting
  }

  const handleRequest = (req, res, pathname) => {
    if (pathname === ESP_STATUS) {
      if (local) return sendJson(res, bridgeStatus(true, 'unprivileged', `Guest Ethernet is attached to ${tap} with slirp4netns NAT.`))
      void probeRelay().then(online => sendJson(res, bridgeStatus(online, online ? 'daemon' : 'none', online
        ? 'The privileged bridge daemon is online.'
        : (lastError || 'WireUp can start an unprivileged TAP/NAT bridge automatically.'))))
      return true
    }
    if (pathname === ESP_START) {
      if (req.method !== 'POST') {
        res.statusCode = 405
        res.setHeader('Allow', 'POST')
        res.end('Unsupported method.')
        return true
      }
      void startLocalBridge().then((ok) => {
        if (ok) {
          return sendJson(res, bridgeStatus(true, 'unprivileged', `WireUp attached guest Ethernet to ${tap} with slirp4netns NAT.`))
        }
        void probeRelay().then(online => sendJson(res, bridgeStatus(online, online ? 'daemon' : 'none', online
          ? 'The privileged bridge daemon is online.'
          : (lastError || 'The local Wi-Fi bridge could not start.'))))
      })
      return true
    }
    return false
  }

  const handleUpgrade = (req, socket, head, pathname) => {
    if (pathname !== ESP_SOCKET) return false
    wss.handleUpgrade(req, socket, head, ws => {
      if (local) {
        local.clients.add(ws)
        ws.on('close', () => { if (local) local.clients.delete(ws) })
        ws.on('error', () => { if (local) local.clients.delete(ws) })
        ws.on('message', (data, isBinary) => {
          const frame = isBinary ? payloadBuffer(data) : null
          if (!frame || frame.length < 14 || frame.length > MAX_FRAME || !local) return
          local.child.stdin?.write(framePacket(frame))
        })
        return
      }

      const tcp = net.connect(port, host)
      const pending = []
      let inbound = Buffer.alloc(0)
      let closed = false
      const close = () => {
        if (closed) return
        closed = true
        tcp.destroy()
        if (ws.readyState === WebSocket.OPEN) ws.close()
      }
      ws.on('close', close)
      ws.on('error', close)
      tcp.on('error', () => {
        if (ws.readyState === WebSocket.OPEN) ws.close(1011, 'Local Wi-Fi bridge daemon is unavailable.')
        close()
      })
      tcp.on('close', close)
      tcp.on('connect', () => { for (const packet of pending.splice(0)) tcp.write(packet) })
      tcp.on('data', (chunk) => {
        inbound = Buffer.concat([inbound, chunk])
        while (inbound.length >= 4) {
          const length = inbound.readUInt32BE(0)
          if (length < 14 || length > MAX_FRAME) {
            if (ws.readyState === WebSocket.OPEN) ws.close(1009, 'Invalid Ethernet frame from bridge daemon.')
            close()
            return
          }
          if (inbound.length < 4 + length) return
          const frame = inbound.subarray(4, 4 + length)
          inbound = inbound.subarray(4 + length)
          if (ws.readyState === WebSocket.OPEN) ws.send(frame)
        }
      })
      ws.on('message', (data, isBinary) => {
        if (!isBinary || closed) return
        const frame = payloadBuffer(data)
        if (!frame || frame.length < 14 || frame.length > MAX_FRAME) return
        const packet = framePacket(frame)
        if (tcp.writable && !pending.length) tcp.write(packet)
        else pending.push(packet)
      })
    })
    return true
  }

  const close = () => {
    stopLocalBridge()
    for (const client of wss.clients) client.close(1001, 'WireUp is closing.')
    wss.close()
  }

  return { handleRequest, handleUpgrade, close }
}

function createAndroidBridge({ log = () => {} }) {
  const applianceUrl = (process.env.ANDROID_APPLIANCE_URL || 'http://127.0.0.1:6090').replace(/\/+$/, '')
  const home = os.homedir()
  const projectsRoot = process.env.WIREUP_PROJECTS_DIR || path.join(home, 'wireup-projects')
  const tokenFile = process.env.ANDROID_APPLIANCE_TOKEN_FILE || path.join(home, '.local/share/android-appliance/appliance/secrets/api-token')
  const configFile = process.env.ANDROID_SNAKE_CONFIG || path.join(
    projectsRoot,
    '3c009cdd13a447d291969b38a48238e8/android-files/snake-controller.json',
  )
  const turnHost = process.env.ANDROID_TURN_HOST || '127.0.0.1'
  const turnPort = Number(process.env.ANDROID_TURN_PORT || 3478)
  let gamePaused = false
  const wss = new WebSocketServer({ noServer: true })

  const token = () => {
    try {
      return require('fs').readFileSync(tokenFile, 'utf8').trim()
    } catch {
      throw new Error(`Android appliance token is unavailable at ${tokenFile}`)
    }
  }

  const config = () => {
    try {
      const data = JSON.parse(require('fs').readFileSync(configFile, 'utf8'))
      if (!data.package || typeof data.package !== 'string') throw new Error('package is missing')
      const start = data.swipe?.start
      if (!Array.isArray(start) || start.length !== 2 || start.some(n => !Number.isFinite(n))) {
        throw new Error('swipe.start must be two finite numbers')
      }
      const distance = Number(data.swipe?.distance)
      const durationMs = Number(data.swipe?.durationMs)
      if (!Number.isFinite(distance) || distance <= 0 || !Number.isFinite(durationMs) || durationMs <= 0) {
        throw new Error('swipe distance and durationMs must be positive numbers')
      }
      const taps = {}
      for (const [key, point] of Object.entries(data.taps ?? {})) {
        if (Array.isArray(point) && point.length === 2 && point.every(value => Number.isFinite(value))) taps[key] = point
      }
      return {
        name: typeof data.name === 'string' && data.name.trim() ? data.name.trim() : undefined,
        package: data.package,
        swipe: { start: [start[0], start[1]], distance, durationMs },
        taps,
      }
    } catch (error) {
      throw new Error(`Android Snake config is invalid: ${error instanceof Error ? error.message : String(error)}`)
    }
  }

  const appliance = async (requestPath, init = {}) => {
    const headers = new Headers(init.headers)
    headers.set('Authorization', `Bearer ${token()}`)
    if (init.body !== undefined) headers.set('Content-Type', 'application/json')
    let response
    try {
      response = await fetch(`${applianceUrl}/api/v1${requestPath}`, { ...init, headers })
    } catch (error) {
      throw new Error(`Android appliance is unreachable: ${error instanceof Error ? error.message : String(error)}`)
    }
    if (!response.ok) {
      const detail = (await response.text()).slice(0, 300)
      throw new Error(`Android appliance ${requestPath} failed (${response.status}): ${detail}`)
    }
    const contentType = response.headers.get('content-type') || ''
    return contentType.includes('json') ? response.json() : response.text()
  }

  const screenshot = async () => {
    const response = await fetch(`${applianceUrl}/api/v1/screenshot?format=png&max_size=480`, {
      headers: { Authorization: `Bearer ${token()}` },
    })
    if (!response.ok) throw new Error('Android appliance screenshot failed')
    return Buffer.from(await response.arrayBuffer())
  }

  const delay = ms => new Promise(resolve => setTimeout(resolve, ms))

  const waitForAndroid = async () => {
    let state = await appliance('/status')
    if (state.state === 'stopped') {
      state = await appliance('/start', { method: 'POST', body: JSON.stringify({ wait: false }) })
    }
    if (state.state !== 'running' || !state.boot_completed) {
      try {
        state = await appliance('/wait', { method: 'POST', body: JSON.stringify({ timeout: 180 }) })
      } catch (error) {
        const latest = await appliance('/status')
        if (latest.state !== 'running' || !latest.boot_completed) throw error
        state = latest
      }
    }
    return state
  }

  const shell = command => appliance('/shell', {
    method: 'POST',
    body: JSON.stringify({ command, timeout: 30 }),
  })

  const uiNodes = async () => {
    const data = await appliance('/ui?format=compact')
    return data.nodes ?? []
  }

  const uiText = async () => (await uiNodes())
    .flatMap(node => [node.text, node.desc, node.class])
    .filter(value => typeof value === 'string')
    .join('\n')

  const foregroundPackage = async () => {
    try {
      const result = await shell('dumpsys window | grep mCurrentFocus')
      return /(?:com\.[\w.]+|[\w.]+)\/[\w.]/.exec(result.stdout ?? '')?.[0]?.split('/')[0] ?? ''
    } catch {
      return ''
    }
  }

  const dismissPlayCoreOverlay = async () => {
    for (let attempt = 0; attempt < 3; attempt++) {
      if ((await foregroundPackage()) !== 'com.android.vending') return
      await shell('input keyevent 4')
      await delay(250)
    }
  }

  const tap = async (cfg, key) => {
    const point = cfg.taps[key]
    if (!point) throw new Error(`Android Snake config has no tap named ${key}`)
    await shell(`input tap ${Math.round(point[0])} ${Math.round(point[1])}`)
  }

  const tapLabel = async (cfg, labels, fallbackKey) => {
    const wanted = new Set(labels.map(label => label.toUpperCase()))
    for (const node of await uiNodes()) {
      const center = node.center
      if (!Array.isArray(center) || center.length !== 2 || center.some(value => !Number.isFinite(Number(value)))) continue
      const values = [node.text, node.desc].filter(value => typeof value === 'string')
      if (!values.some(value => wanted.has(value.trim().toUpperCase()))) continue
      await shell(`input tap ${Math.round(Number(center[0]))} ${Math.round(Number(center[1]))}`)
      return
    }
    await tap(cfg, fallbackKey)
  }

  const ensureGameRunning = async (cfg) => {
    if ((await foregroundPackage()) !== cfg.package) {
      await appliance(`/apps/${encodeURIComponent(cfg.package)}/launch`, { method: 'POST' })
      await delay(450)
    }
    await dismissPlayCoreOverlay()
    const text = await uiText()
    if (/PLAY AGAIN/i.test(text)) {
      await tapLabel(cfg, ['PLAY AGAIN'], 'playAgain')
      gamePaused = false
    } else if (/RESUME GAME\?/i.test(text) || (/RESUME/i.test(text) && /START NEW/i.test(text))) {
      await tapLabel(cfg, ['RESUME'], 'resume')
      gamePaused = false
    } else if (/INFINITY/i.test(text) && /CLASSIC/i.test(text)) {
      await tap(cfg, 'start')
      gamePaused = false
    } else if (gamePaused) {
      await tapLabel(cfg, ['RESUME'], 'resume')
      gamePaused = false
    }
    await delay(150)
    await dismissPlayCoreOverlay()
    return uiText()
  }

  const toggleGame = async (cfg) => {
    if ((await foregroundPackage()) !== cfg.package) {
      await ensureGameRunning(cfg)
      return 'start'
    }
    const text = await uiText()
    if (/PLAY AGAIN/i.test(text)) {
      await tapLabel(cfg, ['PLAY AGAIN'], 'playAgain')
      gamePaused = false
      return 'restart'
    }
    if (/RESUME GAME\?/i.test(text) || (/RESUME/i.test(text) && /START NEW/i.test(text))) {
      await tapLabel(cfg, ['RESUME'], 'resume')
      gamePaused = false
      return 'resume'
    }
    if (/^\s*RESUME\b/im.test(text) && !/SCORE/i.test(text)) {
      await tapLabel(cfg, ['RESUME'], 'resume')
      gamePaused = false
      return 'resume'
    }
    if (gamePaused) {
      await tapLabel(cfg, ['RESUME'], 'resume')
      gamePaused = false
      return 'resume'
    }
    await tap(cfg, 'pause')
    gamePaused = true
    return 'pause'
  }

  const rewriteTurnUrls = (value) => {
    if (!Array.isArray(value)) return value
    return value.map((url) => {
      if (typeof url !== 'string') return url
      const match = /^(turns?|stuns?):(\[[^\]]+\]|[^:?]+):(\d+)(.*)$/i.exec(url)
      if (!match) return url
      const host = turnHost.includes(':') ? `[${turnHost}]` : turnHost
      return `${match[1]}:${host}:${turnPort}${match[4]}`
    })
  }

  const proxySession = (ws) => {
    let upstream
    try {
      upstream = new WebSocket(`${applianceUrl.replace(/^http/, 'ws')}/api/v1/session`, {
        headers: { Authorization: `Bearer ${token()}` },
      })
    } catch (error) {
      ws.close(1011, error instanceof Error ? error.message : 'Android stream is unavailable.')
      return
    }
    const pending = []
    const forward = data => {
      const text = data.toString()
      if (upstream.readyState === WebSocket.OPEN) upstream.send(text)
      else if (upstream.readyState === WebSocket.CONNECTING) pending.push(text)
    }
    ws.on('message', forward)
    upstream.on('open', () => { for (const text of pending.splice(0)) upstream.send(text) })
    upstream.on('message', (data) => {
      if (ws.readyState !== WebSocket.OPEN) return
      let text = data.toString()
      try {
        const message = JSON.parse(text)
        if (message.type === 'stream' && message.state === 'configured' && Array.isArray(message.iceServers)) {
          message.iceServers = message.iceServers.map(server => ({ ...server, urls: rewriteTurnUrls(server.urls) }))
          text = JSON.stringify(message)
        }
      } catch {
        // Forward non-JSON signaling unchanged.
      }
      ws.send(text)
    })
    const closeUpstream = () => {
      if (upstream.readyState === WebSocket.OPEN || upstream.readyState === WebSocket.CONNECTING) upstream.close()
    }
    ws.on('close', closeUpstream)
    ws.on('error', closeUpstream)
    upstream.on('close', (code, reason) => {
      if (ws.readyState === WebSocket.OPEN) ws.close(code, reason.toString().slice(0, 123))
    })
    upstream.on('error', () => {
      if (ws.readyState === WebSocket.OPEN) ws.close(1011, 'Android signaling relay failed.')
      closeUpstream()
    })
  }

  const handleRequest = async (req, res, pathname) => {
    if (pathname !== ANDROID_STATUS && pathname !== ANDROID_INPUT && pathname !== ANDROID_SCREENSHOT) return false
    try {
      if (pathname === ANDROID_SCREENSHOT) {
        if (req.method !== 'GET') {
          res.statusCode = 405
          res.setHeader('Allow', 'GET')
          res.end('Unsupported method.')
          return true
        }
        const png = await screenshot()
        res.statusCode = 200
        res.setHeader('Content-Type', 'image/png')
        res.setHeader('Cache-Control', 'no-store')
        res.setHeader('Content-Length', png.length)
        res.end(png)
        return true
      }

      const state = await waitForAndroid()
      if (pathname === ANDROID_STATUS) {
        const cfg = config()
        return sendJson(res, {
          appliance: state.state ?? 'unknown',
          boot_completed: Boolean(state.boot_completed),
          name: cfg.name ?? cfg.package,
          package: cfg.package,
          controlMode: 'swipes',
          paused: gamePaused,
          ready: true,
        })
      }

      if (req.method !== 'POST') {
        res.statusCode = 405
        res.setHeader('Allow', 'POST')
        res.end('Unsupported method.')
        return true
      }
      const body = JSON.parse((await readBody(req)) || '{}')
      const direction = String(body.direction || '').toUpperCase()
      if (!DIRECTIONS.has(direction)) {
        return sendJson(res, { error: 'direction must be UP, DOWN, LEFT, RIGHT or OK' }, 400)
      }
      const cfg = config()
      let action = 'swipe'
      if (direction === 'OK') {
        action = await toggleGame(cfg)
      } else {
        await ensureGameRunning(cfg)
        const [sx, sy] = cfg.swipe.start
        const d = cfg.swipe.distance
        const targets = {
          UP: [sx, sy - d],
          DOWN: [sx, sy + d],
          LEFT: [sx - d, sy],
          RIGHT: [sx + d, sy],
        }
        const [tx, ty] = targets[direction]
        await shell(`input swipe ${Math.round(sx)} ${Math.round(sy)} ${Math.round(tx)} ${Math.round(ty)} ${Math.round(cfg.swipe.durationMs)}`)
      }
      sendJson(res, { ok: true, direction, action, paused: gamePaused, package: cfg.package })
    } catch (error) {
      if (!res.headersSent) {
        sendJson(res, { error: error instanceof Error ? error.message : String(error) }, 500)
      }
    }
    return true
  }

  const handleUpgrade = (req, socket, head, pathname) => {
    if (pathname !== ANDROID_SESSION) return false
    wss.handleUpgrade(req, socket, head, ws => proxySession(ws))
    return true
  }

  const close = () => {
    for (const client of wss.clients) client.close(1001, 'WireUp is closing.')
    wss.close()
  }

  return { handleRequest, handleUpgrade, close }
}

/**
 * Build the packaged bridge set. `rootDir` is electron/main.cjs's ROOT: the
 * checkout in dev-with-WIREUP_PROD, or resources/app in an installed app.
 */
function createLocalBridges({ rootDir, log } = {}) {
  const esp = createEspWifiBridge({ rootDir: rootDir || process.cwd(), log })
  const android = createAndroidBridge({ log })
  const all = [esp, android]
  return {
    async handleRequest(req, res, pathname) {
      for (const bridge of all) {
        if (await bridge.handleRequest(req, res, pathname)) return true
      }
      return false
    },
    handleUpgrade(req, socket, head, pathname) {
      for (const bridge of all) {
        if (bridge.handleUpgrade(req, socket, head, pathname)) return true
      }
      return false
    },
    close() {
      for (const bridge of all) bridge.close()
    },
  }
}

module.exports = { createLocalBridges }
