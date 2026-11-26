import { Buffer } from 'node:buffer'
import { spawn, type ChildProcess } from 'node:child_process'
import { readFileSync, readdirSync, realpathSync, statSync, writeFileSync } from 'node:fs'
import type { IncomingMessage } from 'node:http'
import net from 'node:net'
import { homedir } from 'node:os'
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
 * Dev-only read/write endpoint for the WireUp project directory. The browser
 * cannot access ~/Desktop/wireup-projects directly, so the viewer calls this.
 */
function serveProjectFiles(): Plugin {
  const root = path.resolve(process.env.WIREUP_PROJECTS_DIR || path.join(homedir(), 'Desktop', 'wireup-projects'))
  const rootPrefix = root + path.sep

  const relativeFiles = (directory: string, prefix = ''): string[] => {
    try {
      return readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
        const relative = prefix ? `${prefix}/${entry.name}` : entry.name
        const absolute = path.join(directory, entry.name)
        if (entry.isDirectory()) return relativeFiles(absolute, relative)
        return entry.isFile() ? [relative] : []
      })
    } catch {
      return []
    }
  }

  const send = (res: any, status: number, type: string, body: string) => {
    res.statusCode = status
    res.setHeader('Content-Type', type)
    res.setHeader('Cache-Control', 'no-store')
    res.end(body)
  }

  const readText = (req: any, maxBytes = 4 * 1024 * 1024): Promise<string> => new Promise((resolve, reject) => {
    const chunks: Buffer[] = []
    let bytes = 0
    req.on('data', (chunk: Buffer) => {
      bytes += chunk.length
      if (bytes <= maxBytes) chunks.push(Buffer.from(chunk))
    })
    req.on('end', () => bytes > maxBytes
      ? reject(new Error('File is too large to save from the browser.'))
      : resolve(Buffer.concat(chunks).toString('utf8')))
    req.on('error', reject)
  })

  return {
    name: 'serve-project-files',
    configureServer(server) {
      server.middlewares.use((req, res, next) => {
        const url = (req.url || '').split('?')[0]
        if (url === '/api/project-files') {
          let projects: Array<{ name: string; files: string[] }> = []
          try {
            projects = readdirSync(root, { withFileTypes: true })
              .filter((entry) => entry.isDirectory())
              .map((entry) => ({ name: entry.name, files: relativeFiles(path.join(root, entry.name)) }))
              .sort((a, b) => a.name.localeCompare(b.name))
          } catch (error) {
            return send(res, 500, 'application/json', JSON.stringify({ error: (error as Error).message }))
          }
          return send(res, 200, 'application/json', JSON.stringify({ root, projects }))
        }
        const read = url.match(/^\/api\/project-files\/(.+)$/)
        if (read) {
          if (!['GET', 'HEAD', 'PUT', 'POST'].includes(req.method || '')) {
            return send(res, 405, 'text/plain', 'Unsupported method.')
          }
          let relative: string
          try {
            relative = decodeURIComponent(read[1])
          } catch {
            return send(res, 400, 'text/plain', 'Invalid file path.')
          }
          const absolute = path.resolve(root, relative)
          if (absolute === root || !absolute.startsWith(rootPrefix)) {
            return send(res, 403, 'text/plain', 'Outside the project directory.')
          }
          try {
            if (!statSync(absolute).isFile()) return send(res, 404, 'text/plain', 'Not a file.')
            if (!realpathSync(absolute).startsWith(rootPrefix)) {
              return send(res, 403, 'text/plain', 'Outside the project directory.')
            }
          } catch (error) {
            return send(res, 404, 'text/plain', (error as Error).message)
          }
          if (req.method === 'PUT' || req.method === 'POST') {
            void readText(req).then((body) => {
              writeFileSync(absolute, body, 'utf8')
              send(res, 200, 'application/json', JSON.stringify({ ok: true, bytes: Buffer.byteLength(body, 'utf8') }))
            }).catch((error) => {
              if (!res.headersSent) send(res, 500, 'text/plain', error instanceof Error ? error.message : 'Could not save the file.')
            })
            return
          }
          try {
            return send(res, 200, 'text/plain; charset=utf-8', readFileSync(absolute, 'utf8'))
          } catch (error) {
            return send(res, 404, 'text/plain', (error as Error).message)
          }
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
          // Bridge endpoints are served by serveEspWifiBridge(), not the backend.
          bypass: (req) => req.url?.startsWith('/api/esp-wifi-bridge') ? false : undefined,
        },
      },
    },
    envDir: repoRoot,
    plugins: [react(), tailwindcss(), serveRepoVendor(), serveProjectFiles(), serveEspWifiBridge(), ignoreVendoredRp2040EvalWarning()],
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
