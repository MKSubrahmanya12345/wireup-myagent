import { getEspBridgeEnabled, getEspBridgeStatus, setEspBridgeEnabled, setEspBridgeStatus, type EspBridgeStatus } from './espNetwork'

const SOCKET_PATH = '/esp-wifi-bridge'
const STATUS_PATH = '/api/esp-wifi-bridge/status'
const START_PATH = '/api/esp-wifi-bridge/start'
const MAX_FRAME_BYTES = 9216
const MAX_QUEUED_FRAMES = 64

type FrameListener = (frame: Uint8Array) => void

function socketUrl(): string {
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${protocol}//${window.location.host}${SOCKET_PATH}`
}

class EspBridgeConnection {
  private socket: WebSocket | null = null
  private connecting: Promise<void> | null = null
  private queue: Uint8Array[] = []
  private listeners = new Set<FrameListener>()
  private intentionalClose = false

  constructor(private readonly projectId: string) {}

  addFrameListener(listener: FrameListener): void {
    this.listeners.add(listener)
  }

  removeFrameListener(listener: FrameListener): void {
    this.listeners.delete(listener)
  }

  connect(): Promise<void> {
    if (!getEspBridgeEnabled(this.projectId)) {
      setEspBridgeStatus(this.projectId, { message: 'Host network bridge is disabled.' })
      return Promise.resolve()
    }
    if (this.socket?.readyState === WebSocket.OPEN) return Promise.resolve()
    if (this.connecting) return this.connecting

    this.intentionalClose = false
    this.connecting = new Promise<void>((resolve, reject) => {
      let socket: WebSocket
      try {
        socket = new WebSocket(socketUrl())
      } catch (error) {
        const message = error instanceof Error ? error.message : 'Could not open the local bridge socket.'
        setEspBridgeStatus(this.projectId, { link: 'error', message })
        this.connecting = null
        reject(error instanceof Error ? error : new Error(message))
        return
      }
      this.socket = socket
      socket.binaryType = 'arraybuffer'
      setEspBridgeStatus(this.projectId, { link: 'connecting', message: 'Connecting to the local Wi-Fi bridge…' })

      let settled = false
      const finish = (error?: Error) => {
        if (settled) return
        settled = true
        this.connecting = null
        if (error) {
          setEspBridgeStatus(this.projectId, { link: 'error', message: error.message })
          reject(error)
        } else {
          setEspBridgeStatus(this.projectId, { link: 'connected', message: 'Guest Ethernet is bridged to the host network.' })
          resolve()
        }
      }

      socket.onopen = () => {
        finish()
        const frames = this.queue.splice(0)
        for (const frame of frames) this.write(frame)
      }
      socket.onmessage = (event: MessageEvent<unknown>) => this.receive(event.data)
      socket.onerror = () => finish(new Error('Local bridge socket failed. Is the Vite dev server running?'))
      socket.onclose = () => {
        this.socket = null
        if (!this.intentionalClose) setEspBridgeStatus(this.projectId, { link: 'disconnected', message: 'Bridge connection closed.' })
        finish(new Error('Local bridge connection closed before it opened.'))
      }
    })
    return this.connecting
  }

  send(frame: Uint8Array): void {
    if (!getEspBridgeEnabled(this.projectId)) return
    if (!(frame instanceof Uint8Array) || frame.length < 14 || frame.length > MAX_FRAME_BYTES) {
      setEspBridgeStatus(this.projectId, { link: 'error', message: 'Refused an invalid Ethernet frame.' })
      return
    }
    const copy = frame.slice()
    if (this.socket?.readyState === WebSocket.OPEN) {
      this.write(copy)
      return
    }
    if (this.queue.length >= MAX_QUEUED_FRAMES) {
      setEspBridgeStatus(this.projectId, { link: 'error', message: 'Bridge queue full; dropping guest frames.' })
      return
    }
    this.queue.push(copy)
    if (!this.connecting && !this.socket) void this.connect().catch(() => {})
  }

  close(reason = 'Host network bridge is disabled.'): void {
    this.intentionalClose = true
    this.queue.length = 0
    if (this.socket && (this.socket.readyState === WebSocket.OPEN || this.socket.readyState === WebSocket.CONNECTING)) {
      this.socket.close(1000, 'Bridge disconnected.')
    }
    this.socket = null
    setEspBridgeStatus(this.projectId, { link: 'disconnected', message: reason })
  }

  private write(frame: Uint8Array): void {
    const socket = this.socket
    if (!socket || socket.readyState !== WebSocket.OPEN) return
    try {
      // Vite adds the length prefix for the local relay; the browser sends raw Ethernet frames.
      socket.send(new Uint8Array(frame))
    } catch (error) {
      setEspBridgeStatus(this.projectId, {
        link: 'error',
        message: error instanceof Error ? error.message : 'Could not send a guest Ethernet frame.',
      })
    }
  }

  private receive(data: unknown): void {
    if (!(data instanceof ArrayBuffer)) return
    const frame = new Uint8Array(data)
    if (frame.length < 14 || frame.length > MAX_FRAME_BYTES) {
      setEspBridgeStatus(this.projectId, { link: 'error', message: 'Bridge daemon sent an invalid Ethernet frame.' })
      return
    }
    for (const listener of this.listeners) {
      try { listener(frame) } catch { /* one inspector must not stop network delivery */ }
    }
  }
}

const connections = new Map<string, EspBridgeConnection>()

function connection(projectId: string): EspBridgeConnection {
  let value = connections.get(projectId)
  if (!value) {
    value = new EspBridgeConnection(projectId)
    connections.set(projectId, value)
  }
  return value
}

/** Open the relay WebSocket before guest firmware starts sending Wi-Fi frames. */
export function connectEspBridge(projectId: string): Promise<void> {
  return connection(projectId).connect()
}

/** Send one guest Ethernet frame to the local TAP/NAT bridge. */
export function sendEspBridgeFrame(projectId: string, frame: Uint8Array): void {
  connection(projectId).send(frame)
}

/** Subscribe to Ethernet frames coming back from the host network. */
export function onEspBridgeFrame(projectId: string, listener: FrameListener): () => void {
  const value = connection(projectId)
  value.addFrameListener(listener)
  return () => value.removeFrameListener(listener)
}

export function disconnectEspBridge(projectId: string, reason?: string): void {
  connection(projectId).close(reason)
}

/** Check whether the local bridge relay is listening. */
export async function refreshEspBridgeRelayStatus(projectId: string): Promise<EspBridgeStatus> {
  setEspBridgeStatus(projectId, { relay: 'unknown', message: 'Checking the local Wi-Fi bridge…' })
  try {
    const response = await fetch(STATUS_PATH, { cache: 'no-store' })
    if (!response.ok) throw new Error(`Bridge status returned HTTP ${response.status}.`)
    const value = await response.json() as BridgeStatusResponse
    return applyBridgeStatus(projectId, value)
  } catch (error) {
    return setEspBridgeStatus(projectId, {
      relay: 'offline',
      message: error instanceof Error ? error.message : 'Could not check the local Wi-Fi bridge.',
    })
  }
}

type BridgeStatusResponse = {
  relay?: unknown
  mode?: unknown
  message?: unknown
  tap?: unknown
  host?: unknown
  port?: unknown
}

function applyBridgeStatus(projectId: string, value: BridgeStatusResponse): EspBridgeStatus {
  const online = value.relay === 'online'
  const mode = value.mode === 'unprivileged' || value.mode === 'daemon' ? value.mode : 'none'
  const detail = typeof value.message === 'string' && value.message ? value.message : mode === 'unprivileged'
    ? 'Guest Ethernet is bridged through the local TAP/NAT relay.'
    : mode === 'daemon'
      ? 'The privileged bridge daemon is online.'
      : 'The local Wi-Fi bridge is offline.'
  return setEspBridgeStatus(projectId, {
    relay: online ? 'online' : 'offline',
    message: `${detail} (${String(value.tap ?? 'tap-wireup')}, ${String(value.host ?? '127.0.0.1')}:${String(value.port ?? 8787)}).`,
  })
}

/**
 * WireUp-owned setup: enable the bridge, start its unprivileged TAP/NAT relay if
 * needed, and open the guest Ethernet socket. No user command or button needed.
 */
export async function ensureEspBridgeRelay(projectId: string): Promise<EspBridgeStatus> {
  setEspBridgeEnabled(projectId, true)
  setEspBridgeStatus(projectId, { relay: 'unknown', message: 'Starting the local Wi-Fi bridge…' })
  try {
    const response = await fetch(START_PATH, { method: 'POST', cache: 'no-store' })
    if (!response.ok) throw new Error(`Bridge start returned HTTP ${response.status}.`)
    const status = applyBridgeStatus(projectId, await response.json() as BridgeStatusResponse)
    if (status.relay === 'online') {
      await connectEspBridge(projectId).catch((error: unknown) => {
        setEspBridgeStatus(projectId, {
          link: 'error',
          message: error instanceof Error ? error.message : 'Could not open the guest Ethernet socket.',
        })
      })
    }
    return getEspBridgeStatus(projectId)
  } catch (error) {
    return setEspBridgeStatus(projectId, {
      relay: 'offline',
      message: error instanceof Error ? error.message : 'Could not start the local Wi-Fi bridge.',
    })
  }
}
