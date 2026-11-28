import { Buffer } from 'node:buffer'
import { spawn, type ChildProcess } from 'node:child_process'
import { readFileSync } from 'node:fs'
import type { IncomingMessage } from 'node:http'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'
import type { Duplex } from 'node:stream'
import { fileURLToPath, pathToFileURL, URL } from 'node:url'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import { defineConfig, loadEnv, type Plugin } from 'vite'
import WebSocket, { WebSocketServer, type RawData } from 'ws'

// Vite root is wireup-mcp/frontend/; the vendored simulator lives one level up.
const repoRoot = fileURLToPath(new URL('..', import.meta.url))
const frontendAnchor = fileURLToPath(new URL('./src/main.tsx', import.meta.url))

/** Resolve bare imports inside vendored sources against this frontend's node_modules. */
function serveRepoVendor(): Plugin {
  return {
    name: 'serve-repo-vendor',
    async resolveId(source, importer, options) {
      if (
        importer?.includes('/vendor/') &&
        !source.startsWith('.') &&
        !source.startsWith('/') &&
        !source.startsWith('@/') &&
        !source.startsWith('@pro') &&
        !source.startsWith('@velxio')
      ) {
        return this.resolve(source, frontendAnchor, { ...options, skipSelf: true })
      }
      return null
    },
    configureServer(server) {
      server.middlewares.use((req, _res, next) => {
        if (req.url?.startsWith('/vendor/')) {
          req.url = '/@fs/' + pathToFileURL(repoRoot).href.slice('file:///'.length) + req.url.slice(1)
        }
        next()
      })
    },
  }
}

/**
 * Dev-only relay between the emulator's guest Ethernet frames and the local
 * TAP/NAT daemon. The daemon does real DHCP/DNS/NAT; this endpoint never
 * fabricates API responses.
 */
function serveEspWifiBridge(): Plugin {
  const host = process.env.ESP_WIFI_BRIDGE_HOST || '127.0.0.1'
  const port = Number(process.env.ESP_WIFI_BRIDGE_PORT || 8787)
  const tap = process.env.ESP_WIFI_BRIDGE_TAP || 'tap-wireup'
  const cidr = process.env.ESP_WIFI_BRIDGE_NET || '10.13.37.0/24'
  const statusPath = '/api/esp-wifi-bridge/status'
  const startPath = '/api/esp-wifi-bridge/start'
  const socketPath = '/esp-wifi-bridge'
  const maxFrame = 9216
  const script = path.resolve(repoRoot, 'frontend', 'scripts', 'esp-wifi-bridge-user.py')
  const python = process.env.PYTHON || 'python3'
  const unshare = process.env.ESP_WIFI_BRIDGE_UNSHARE || 'unshare'
  const slirpBinary = process.env.ESP_WIFI_BRIDGE_SLIRP || 'slirp4netns'

  type LocalBridge = {
    child: ChildProcess
    slirp: ChildProcess | null
    clients: Set<WebSocket>
  }
  let local: LocalBridge | null = null
  let starting: Promise<boolean> | null = null
  let lastError = ''

  const sendJson = (res: any, value: unknown) => {
    res.statusCode = 200
    res.setHeader('Content-Type', 'application/json')
    res.setHeader('Cache-Control', 'no-store')
    res.end(JSON.stringify(value))
  }

  const probeRelay = () => new Promise<boolean>((resolve) => {
    const socket = net.connect(port, host)
    let settled = false
    const finish = (online: boolean) => {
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

  const payloadBuffer = (data: RawData): Buffer | null => {
    if (Buffer.isBuffer(data)) return data
    if (Array.isArray(data)) return Buffer.concat(data)
    if (data instanceof ArrayBuffer) return Buffer.from(data)
    return null
  }

  const bridgeStatus = (online: boolean, mode: 'unprivileged' | 'daemon' | 'none', message: string) => ({
    relay: online ? 'online' : 'offline', mode, message, host, port, tap,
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
  const startLocalBridge = (): Promise<boolean> => {
    if (local) return Promise.resolve(true)
    if (starting) return starting
    lastError = ''
    starting = new Promise<boolean>((resolve) => {
      const env = {
        ...process.env,
        ESP_WIFI_BRIDGE_TAP: tap,
        ESP_WIFI_BRIDGE_NET: cidr,
        ESP_WIFI_BRIDGE_GATEWAY: process.env.ESP_WIFI_BRIDGE_GATEWAY || '10.13.37.2',
        ESP_WIFI_BRIDGE_DNS: process.env.ESP_WIFI_BRIDGE_DNS || '10.13.37.3',
        ESP_WIFI_BRIDGE_GUEST: process.env.ESP_WIFI_BRIDGE_GUEST || '10.13.37.15',
      }
      const child = spawn(
        unshare,
        ['--user', '--map-root-user', '--net', python, '-u', script],
        { stdio: ['pipe', 'pipe', 'pipe'], env },
      )
      let stderr = ''
      let inbound = Buffer.alloc(0)
      let settled = false
      let slirp: ChildProcess | null = null

      const finish = (ok: boolean, error?: string) => {
        if (settled) return
        settled = true
        clearTimeout(timer)
        if (!ok) {
          lastError = error || 'The local Wi-Fi bridge could not start.'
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

      const timer = setTimeout(() => finish(false, `Timed out waiting for ${tap}. ${stderr.slice(-300)}`), 12_000)
      child.stderr?.on('data', (chunk: Buffer) => {
        stderr += chunk.toString()
        if (stderr.includes('BRIDGE_READY')) finish(true)
        else if (stderr.includes('BRIDGE_ERROR')) finish(false, stderr.split('\n').find(line => line.includes('BRIDGE_ERROR')))
      })
      child.on('error', error => finish(false, error.message))
      child.on('exit', code => { if (!settled) finish(false, `Bridge worker exited (${code}). ${stderr.slice(-300)}`) })
      child.stdout?.on('data', (chunk: Buffer) => {
        inbound = Buffer.concat([inbound, chunk])
        while (inbound.length >= 4) {
          const length = inbound.readUInt32BE(0)
          if (length < 14 || length > maxFrame) { inbound = Buffer.alloc(0); return }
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
      slirp.stderr?.on('data', (chunk: Buffer) => { stderr += chunk.toString() })
      slirp.on('error', error => finish(false, `slirp4netns failed: ${error.message}`))
      slirp.on('exit', (code, signalName) => {
        if (!settled && signalName !== 'SIGTERM') finish(false, `slirp4netns exited (${code ?? signalName}). ${stderr.slice(-300)}`)
      })
    })
    return starting
  }

  return {
    name: 'serve-esp-wifi-bridge',
    configureServer(server) {
      server.middlewares.use((req, res, next) => {
        const url = (req.url || '').split('?')[0]
        if (url === statusPath) {
          if (local) return sendJson(res, bridgeStatus(true, 'unprivileged', `Guest Ethernet is attached to ${tap} with slirp4netns NAT.`))
          void probeRelay().then((online) => sendJson(res, bridgeStatus(online, online ? 'daemon' : 'none', online
            ? 'The privileged bridge daemon is online.'
            : (lastError || 'WireUp can start an unprivileged TAP/NAT bridge automatically.'))))
          return
        }
        if (url === startPath) {
          if (req.method !== 'POST') {
            res.statusCode = 405
            res.end('Unsupported method.')
            return
          }
          void startLocalBridge().then((ok) => {
            if (ok) return sendJson(res, bridgeStatus(true, 'unprivileged', `WireUp attached guest Ethernet to ${tap} with slirp4netns NAT.`))
            void probeRelay().then((online) => sendJson(res, bridgeStatus(online, online ? 'daemon' : 'none', online
              ? 'The privileged bridge daemon is online.'
              : (lastError || 'The local Wi-Fi bridge could not start.'))))
          })
          return
        }
        next()
      })

      const httpServer = server.httpServer
      if (!httpServer) return
      const wss = new WebSocketServer({ noServer: true })

      const onUpgrade = (request: IncomingMessage, socket: Duplex, head: Buffer) => {
        const pathname = new URL(request.url || '/', 'http://127.0.0.1').pathname
        if (pathname !== socketPath) return
        wss.handleUpgrade(request, socket, head, (ws) => wss.emit('connection', ws, request))
      }
      httpServer.on('upgrade', onUpgrade)
      httpServer.once('close', () => {
        httpServer.off('upgrade', onUpgrade)
        stopLocalBridge()
        for (const client of wss.clients) client.close(1001, 'Vite server stopped.')
        wss.close()
      })

      wss.on('connection', (ws: WebSocket) => {
        if (local) {
          local.clients.add(ws)
          ws.on('close', () => { if (local) local.clients.delete(ws) })
          ws.on('error', () => { if (local) local.clients.delete(ws) })
          ws.on('message', (data: RawData, isBinary: boolean) => {
            const frame = isBinary ? payloadBuffer(data) : null
            if (!frame || frame.length < 14 || frame.length > maxFrame || !local) return
            const packet = Buffer.allocUnsafe(4 + frame.length)
            packet.writeUInt32BE(frame.length, 0)
            frame.copy(packet, 4)
            local.child.stdin?.write(packet)
          })
          return
        }

        const tcp = net.connect(port, host)
        const pending: Buffer[] = []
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
        tcp.on('connect', () => {
          for (const packet of pending.splice(0)) tcp.write(packet)
        })
        tcp.on('data', (chunk) => {
          inbound = Buffer.concat([inbound, chunk])
          while (inbound.length >= 4) {
            const length = inbound.readUInt32BE(0)
            if (length < 14 || length > maxFrame) {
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
        ws.on('message', (data: RawData, isBinary: boolean) => {
          if (!isBinary || closed) return
          const frame = payloadBuffer(data)
          if (!frame || frame.length < 14 || frame.length > maxFrame) return
          const packet = Buffer.allocUnsafe(4 + frame.length)
          packet.writeUInt32BE(frame.length, 0)
          frame.copy(packet, 4)
          if (tcp.writable && !pending.length) tcp.write(packet)
          else pending.push(packet)
        })
      })
    },
  }
}

/**
 * Dev-only bridge from the ESP32 hardware buttons to the local Android
 * appliance. Firmware prints `WUANDROID:<DIRECTION>` on UART; the browser
 * runtime posts it here, and this plugin translates it into ADB input on the
 * already-installed Play Store Snake game. The appliance token is read from
 * its private on-disk secret and is never sent to the browser or stored in a
 * WireUp project.
 */
function serveAndroidSnakeBridge(): Plugin {
  const applianceUrl = (process.env.ANDROID_APPLIANCE_URL || 'http://127.0.0.1:6090').replace(/\/+$/, '')
  const home = os.homedir()
  const projectsRoot = process.env.WIREUP_PROJECTS_DIR || path.join(home, 'wireup-projects')
  const tokenFile = process.env.ANDROID_APPLIANCE_TOKEN_FILE || path.join(home, '.local/share/android-appliance/appliance/secrets/api-token')
  const configFile = process.env.ANDROID_SNAKE_CONFIG || path.join(projectsRoot, '3c009cdd13a447d291969b38a48238e8/android-files/snake-controller.json')
  const statusPath = '/api/android-bridge/status'
  const inputPath = '/api/android-bridge/input'
  const screenshotPath = '/api/android-bridge/screenshot'
  // Kept outside /api so the Vite dev proxy does not claim the WS upgrade.
  const sessionPath = '/android-bridge/session'
  const directions = new Set(['UP', 'DOWN', 'LEFT', 'RIGHT', 'OK'])
  // The game draws its pause overlay on a canvas, so it is invisible to the
  // accessibility tree. Track the toggle here to make OK a real toggle.
  let gamePaused = false
  // The appliance derives TURN URLs from the Host header of the signaling
  // request. The browser reaches the published TURN port on localhost, so
  // rewrite only the URLs in the signaling reply; credentials stay untouched.
  const turnHost = process.env.ANDROID_TURN_HOST || '127.0.0.1'
  const turnPort = Number(process.env.ANDROID_TURN_PORT || 3478)

  type BridgeConfig = {
    name?: string
    package: string
    swipe: { start: [number, number]; distance: number; durationMs: number }
    taps: Record<string, [number, number]>
  }

  const sendJson = (res: any, value: unknown, status = 200) => {
    res.statusCode = status
    res.setHeader('Content-Type', 'application/json')
    res.setHeader('Cache-Control', 'no-store')
    res.end(JSON.stringify(value))
  }

  const token = () => {
    try {
      return readFileSync(tokenFile, 'utf8').trim()
    } catch {
      throw new Error(`Android appliance token is unavailable at ${tokenFile}`)
    }
  }

  const config = (): BridgeConfig => {
    try {
      const data = JSON.parse(readFileSync(configFile, 'utf8')) as Partial<BridgeConfig>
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
      const taps: Record<string, [number, number]> = {}
      for (const [key, point] of Object.entries(data.taps ?? {})) {
        if (Array.isArray(point) && point.length === 2 && point.every(n => Number.isFinite(n))) {
          taps[key] = [point[0], point[1]]
        }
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

  const appliance = async (path: string, init: RequestInit = {}) => {
    const headers = new Headers(init.headers)
    headers.set('Authorization', `Bearer ${token()}`)
    if (init.body !== undefined) headers.set('Content-Type', 'application/json')
    let response: Response
    try {
      response = await fetch(`${applianceUrl}/api/v1${path}`, { ...init, headers })
    } catch (error) {
      throw new Error(`Android appliance is unreachable: ${error instanceof Error ? error.message : String(error)}`)
    }
    if (!response.ok) {
      const detail = (await response.text()).slice(0, 300)
      throw new Error(`Android appliance ${path} failed (${response.status}): ${detail}`)
    }
    const contentType = response.headers.get('content-type') || ''
    return contentType.includes('json') ? response.json() : response.text()
  }

  /** Raw PNG proxy: the browser never sees the appliance token. */
  const screenshot = async () => {
    const headers = new Headers()
    headers.set('Authorization', `Bearer ${token()}`)
    let response: Response
    try {
      response = await fetch(`${applianceUrl}/api/v1/screenshot?format=png&max_size=480`, { headers })
    } catch (error) {
      throw new Error(`Android appliance screenshot is unreachable: ${error instanceof Error ? error.message : String(error)}`)
    }
    if (!response.ok) {
      throw new Error(`Android appliance screenshot failed (${response.status})`)
    }
    return Buffer.from(await response.arrayBuffer())
  }

  const delay = (ms: number) => new Promise(resolve => setTimeout(resolve, ms))

  const waitForAndroid = async () => {
    let state = await appliance('/status') as { state?: string; boot_completed?: boolean }
    if (state.state === 'stopped') {
      state = await appliance('/start', { method: 'POST', body: JSON.stringify({ wait: false }) }) as { state?: string; boot_completed?: boolean }
    }
    if (state.state !== 'running' || !state.boot_completed) {
      try {
        state = await appliance('/wait', { method: 'POST', body: JSON.stringify({ timeout: 180 }) }) as { state?: string; boot_completed?: boolean }
      } catch (error) {
        // A boot that times out still leaves the appliance usable; report its
        // latest state so the caller can decide whether to retry.
        const latest = await appliance('/status') as { state?: string; boot_completed?: boolean }
        if (latest.state !== 'running' || !latest.boot_completed) throw error
        state = latest
      }
    }
    return state
  }

  const shell = (command: string) => appliance('/shell', {
    method: 'POST',
    body: JSON.stringify({ command, timeout: 30 }),
  })

  const uiNodes = async () => {
    const data = await appliance('/ui?format=compact') as { nodes?: Array<Record<string, unknown>> }
    return data.nodes ?? []
  }

  const uiText = async () => (await uiNodes())
    .flatMap(node => [node.text, node.desc, node.class])
    .filter(value => typeof value === 'string')
    .join('\n')

  const foregroundPackage = async () => {
    try {
      const result = await shell('dumpsys window | grep mCurrentFocus') as { stdout?: string }
      return /(?:com\.[\w.]+|[\w.]+)\/[\w.]/.exec(result.stdout ?? '')?.[0]?.split('/')[0] ?? ''
    } catch {
      return ''
    }
  }

  /**
   * Snaky opens a Play Core acquisition screen on cold start in this emulator.
   * It sits above the game indefinitely and would swallow every swipe, so send
   * Back until the game is focused again.
   */
  const dismissPlayCoreOverlay = async () => {
    for (let attempt = 0; attempt < 3; attempt++) {
      if ((await foregroundPackage()) !== 'com.android.vending') return
      await shell('input keyevent 4')
      await delay(250)
    }
  }

  const tap = async (cfg: BridgeConfig, key: string) => {
    const point = cfg.taps[key]
    if (!point) throw new Error(`Android Snake config has no tap named ${key}`)
    await shell(`input tap ${Math.round(point[0])} ${Math.round(point[1])}`)
  }

  /**
   * Prefer the live accessibility bounds: Snaky moves its RESUME button
   * between the pause menu and the cold-start resume dialog.
   */
  const tapLabel = async (cfg: BridgeConfig, labels: string[], fallbackKey: string) => {
    const wanted = new Set(labels.map(label => label.toUpperCase()))
    for (const node of await uiNodes()) {
      const center = node.center
      if (!Array.isArray(center) || center.length !== 2 || center.some(value => !Number.isFinite(Number(value)))) continue
      const values = [node.text, node.desc].filter((value): value is string => typeof value === 'string')
      if (!values.some(value => wanted.has(value.trim().toUpperCase()))) continue
      await shell(`input tap ${Math.round(Number(center[0]))} ${Math.round(Number(center[1]))}`)
      return
    }
    await tap(cfg, fallbackKey)
  }

  /** Bring the game forward only when it is not already focused. */
  const ensureGameRunning = async (cfg: BridgeConfig) => {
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
      // A relaunch of a game already in progress shows the resume dialog.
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

  /** OK is a toggle, never a side effect of a direction. */
  const toggleGame = async (cfg: BridgeConfig) => {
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

  const readBody = (req: IncomingMessage) => new Promise<string>((resolve, reject) => {
    const chunks: Buffer[] = []
    req.on('data', chunk => chunks.push(Buffer.from(chunk)))
    req.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')))
    req.on('error', reject)
  })

  const rewriteTurnUrls = (value: unknown): unknown => {
    if (!Array.isArray(value)) return value
    return value.map((url: unknown) => {
      if (typeof url !== 'string') return url
      const match = /^(turns?|stuns?):(\[[^\]]+\]|[^:?]+):(\d+)(.*)$/i.exec(url)
      if (!match) return url
      const host = turnHost.includes(':') ? `[${turnHost}]` : turnHost
      return `${match[1]}:${host}:${turnPort}${match[4]}`
    })
  }

  /** Proxy the appliance's WebRTC signaling without giving the browser its token. */
  const proxySession = (ws: WebSocket) => {
    let upstream: WebSocket
    try {
      upstream = new WebSocket(`${applianceUrl.replace(/^http/, 'ws')}/api/v1/session`, {
        headers: { Authorization: `Bearer ${token()}` },
      })
    } catch (error) {
      ws.close(1011, error instanceof Error ? error.message : 'Android stream is unavailable.')
      return
    }
    const pending: string[] = []
    const forward = (data: RawData) => {
      const text = data.toString()
      if (upstream.readyState === WebSocket.OPEN) upstream.send(text)
      else if (upstream.readyState === WebSocket.CONNECTING) pending.push(text)
    }
    ws.on('message', forward)
    upstream.on('open', () => {
      for (const text of pending.splice(0)) upstream.send(text)
    })
    upstream.on('message', (data: RawData) => {
      if (ws.readyState !== WebSocket.OPEN) return
      let text = data.toString()
      try {
        const message = JSON.parse(text) as { type?: string; state?: string; iceServers?: Array<{ urls?: unknown }> }
        if (message.type === 'stream' && message.state === 'configured' && Array.isArray(message.iceServers)) {
          message.iceServers = message.iceServers.map(server => ({ ...server, urls: rewriteTurnUrls(server.urls) }))
          text = JSON.stringify(message)
        }
      } catch {
        // Forward non-JSON data unchanged.
      }
      ws.send(text)
    })
    const closeUpstream = () => { if (upstream.readyState === WebSocket.OPEN || upstream.readyState === WebSocket.CONNECTING) upstream.close() }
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

  return {
    name: 'serve-android-snake-bridge',
    configureServer(server) {
      const httpServer = server.httpServer
      if (httpServer) {
        const wss = new WebSocketServer({ noServer: true })
        const onUpgrade = (request: IncomingMessage, socket: Duplex, head: Buffer) => {
          const pathname = new URL(request.url || '/', 'http://127.0.0.1').pathname
          if (pathname !== sessionPath) return
          wss.handleUpgrade(request, socket, head, ws => proxySession(ws as WebSocket))
        }
        httpServer.on('upgrade', onUpgrade)
        httpServer.once('close', () => {
          httpServer.off('upgrade', onUpgrade)
          for (const client of wss.clients) client.close(1001, 'Vite server stopped.')
          wss.close()
        })
      }

      server.middlewares.use(async (req, res, next) => {
        const url = (req.url || '').split('?')[0]
        if (url !== statusPath && url !== inputPath && url !== screenshotPath) return next()

        try {
          if (url === screenshotPath) {
            if (req.method !== 'GET') {
              res.statusCode = 405
              res.setHeader('Allow', 'GET')
              return res.end('Unsupported method.')
            }
            const png = await screenshot()
            res.statusCode = 200
            res.setHeader('Content-Type', 'image/png')
            res.setHeader('Cache-Control', 'no-store')
            return res.end(png)
          }

          const state = await waitForAndroid()
          if (url === statusPath) {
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
            return res.end('Unsupported method.')
          }
          const body = JSON.parse((await readBody(req)) || '{}') as { direction?: string }
          const direction = String(body.direction || '').toUpperCase()
          if (!directions.has(direction)) {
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
            const targets: Record<string, [number, number]> = {
              UP: [sx, sy - d],
              DOWN: [sx, sy + d],
              LEFT: [sx - d, sy],
              RIGHT: [sx + d, sy],
            }
            const [tx, ty] = targets[direction]
            await shell(`input swipe ${Math.round(sx)} ${Math.round(sy)} ${Math.round(tx)} ${Math.round(ty)} ${Math.round(cfg.swipe.durationMs)}`)
          }
          return sendJson(res, { ok: true, direction, action, paused: gamePaused, package: cfg.package })
        } catch (error) {
          return sendJson(res, { error: error instanceof Error ? error.message : String(error) }, 500)
        }
      })
    },
  }
}

/** rp2040js probes require() via eval(); suppress only that vendored warning. */
function ignoreVendoredRp2040EvalWarning(): Plugin {
  return {
    name: 'ignore-vendored-rp2040-eval-warning',
    onLog(level, log) {
      if (
        level === 'warn' &&
        log.message?.includes('direct `eval`') &&
        (log.id?.includes('rp2040js') || log.loc?.file?.includes('rp2040js'))
      ) {
        return false
      }
      return undefined
    },
  }
}

export default defineConfig(({ mode }) => {
  const backendPort = Number(loadEnv(mode, repoRoot, '').BACKEND_PORT || process.env.BACKEND_PORT || 8000)

  return {
    server: {
      fs: { allow: [repoRoot] },
      proxy: {
        '/api': {
          target: `http://127.0.0.1:${backendPort}`,
          ws: true,
          changeOrigin: true,
          // Local bridge endpoints are served by Vite plugins, not the backend.
          bypass: (req) => req.url?.startsWith('/api/esp-wifi-bridge') || req.url?.startsWith('/api/android-bridge') ? false : undefined,
        },
      },
    },
    envDir: repoRoot,
    plugins: [react(), tailwindcss(), serveRepoVendor(), serveEspWifiBridge(), serveAndroidSnakeBridge(), ignoreVendoredRp2040EvalWarning()],
    assetsInclude: ['**/*.wasm'],
    optimizeDeps: { include: ['avr8js', 'rp2040js', '@wokwi/elements', 'littlefs'] },
    build: { chunkSizeWarningLimit: 2000 },
    resolve: {
      alias: {
        '@': fileURLToPath(new URL('./src', import.meta.url)),
        '@pro': fileURLToPath(new URL('../vendor/velxio/frontend/src/__pro_stub__', import.meta.url)),
        '@velxio': fileURLToPath(new URL('../vendor/velxio/frontend/src', import.meta.url)),
      },
      dedupe: ['react', 'react-dom', 'zustand'],
    },
  }
})
