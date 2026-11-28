import { AVRSimulator } from '../../../vendor/velxio/frontend/src/simulation/AVRSimulator'
import { PinManager } from '../../../vendor/velxio/frontend/src/simulation/PinManager'
import { verifyHexChecksum } from '../../../vendor/velxio/frontend/src/utils/hexParser'
import { reportBrowserDiagnostics, runtimeUrl } from '../lib/hardware'
import { connectionStatusForClose, heartbeatAction, progressVerdict } from './runtimePolicy'
import { ESP_BOARDS, EspEmulator, espChip, espPinExists, validateEspArtifact } from './espEmulator'
import { EspFrameParser, EspVirtualDisplay, firmwareUsesEspVirtualDisplay, hasEspVirtualDisplayOled, isEspVirtualDisplayType } from './espVirtualDisplay'
import { RuntimeDiagnostics, installDiagnosticsHook } from './diagnostics'
import { VelxioParts } from './velxioParts'
import type { PeripheralState, PicoPeripheralSimulator } from './velxioParts'
import type { HardwareArtifact, HardwareProject, WireEndpoint } from '../lib/hardware'

export type DigitalSample = { pin: string; level: boolean; time_ms: number; cycles: number }
export type RuntimeChannel = { pin: string; level: boolean | null; drive: string }
export type InstrumentationSnapshot = {
  board: string | null; artifact_id: string | null; clock_hz: number; simulated_ms: number
  capacity: number; dropped_samples: number; samples: DigitalSample[]; channels: RuntimeChannel[]
}
export type RuntimeResults = {
  running: boolean; engine: string; artifact_id: string | null; cycles: number; simulated_ms: number
  serial: string; serial_link: unknown; pins: Record<string, { level: boolean | null; drive: string }>
  limitations: string[]; board?: string | null; clock_hz?: number; samples?: DigitalSample[]
  channel?: string | null
  sample_capacity?: number; dropped_samples?: number; state?: string; error?: string | null
  stop_reason?: string | null
  /** Honest execution state: guest time can freeze while the tab is hidden. */
  progress?: 'running' | 'paused-hidden' | 'stalled' | 'stopped'
  /** Wall time that elapsed while the tab was hidden and guest time could not advance. */
  wall_time_gap_ms?: number
  peripherals?: Record<string, PeripheralState>; support_warnings?: string[]
}
export type RuntimeArtifact = Omit<HardwareArtifact, 'hex'> & {
  hex?: string; program?: string; bin?: string; encoding?: string; load_address?: number; size_bytes?: number
  chip?: string; image_kind?: string; flash_size_bytes?: number; source?: string
}
type Simulator = Pick<AVRSimulator, 'pinManager' | 'onBaudRateChange' | 'onPinChangeWithTime' | 'stop' | 'isRunning' | 'getClockHz' | 'getCurrentCycles' | 'setPinState'> & {
  start(): void | Promise<void>
  onSerialData: ((char: string, uart?: number) => void) | null
  getBusBinding(): { uart?: { receive(byte: number): void }[] }
  injectByte?(byte: number): void
}
type PicoSimulator = Simulator & PicoPeripheralSimulator & { loadBinary(base64: string): void }
// Bundle the upstream module without imposing its older rp2040js declarations on the application.
const picoModules = import.meta.glob<{ RP2040Simulator: new (pins: PinManager) => PicoSimulator }>('../../../vendor/velxio/frontend/src/simulation/RP2040Simulator.ts', { eager: true })
const RP2040Simulator = picoModules['../../../vendor/velxio/frontend/src/simulation/RP2040Simulator.ts'].RP2040Simulator
const SAMPLE_CAPACITY = 8192
// ~2.5 minutes of retries: enough to ride out a free-plan cold start (~60 s).
const MAX_RECONNECT_ATTEMPTS = 12
// Liveness is measured from the last message received, never from a local timer:
// browsers throttle background timers to once a minute, so a "missed" pong usually
// means the tab was throttled, not that the socket is dead.
const HEARTBEAT_INTERVAL_MS = 20_000
const HEARTBEAT_TIMEOUT_MS = 45_000
// Guest cycles are sampled every 150 ms; three misses is a freeze, not a hiccup.
const PROGRESS_GRACE_MS = 1_500
const AVR_BOARDS = new Set(['arduino-uno', 'arduino-nano', 'arduino-mega'])
const PICO_BOARDS = new Set(['pi-pico', 'pi-pico-w'])
const activeRuntimes = new Set<HardwareRuntime>()

// These are fixed descriptions, not per-results state: build them once instead of
// re-creating the same strings on every 150 ms publish.
const SHARED_LIMITATIONS_HEAD = [
  'LED wiring is digital continuity only; resistor current and analog/SPICE measurements are not modeled by this runtime.',
  'LEDs and rail-connected pushbuttons retain digital behavior. The scoped Uno/Nano/Mega adapter reuses upstream rotary and slide potentiometer ADC, servo pulse decoding and HC-SR04 timed echo behavior only with valid board-specific signals and the selected board’s 5V/ground wiring. Nano A6/A7 accept potentiometer ADC input only. Common-cathode RGB digital/PWM channels and DHT22 temperature/humidity are connected through the original upstream models. Common-anode RGB and these Pico peripheral paths are not enabled.',
]
const SHARED_LIMITATIONS_TAIL = [
  'Photoresistor AO and NTC OUT reuse the original upstream voltage-generating models on Uno A0–A5 only, with VCC on Uno 5V and GND on its ground net. Controls are lux (0–1000, default 500) and temperature in Celsius (−40–125, default 25). Photoresistor DO only observes GPIO for its indicator; no comparator output or physical light curve is modeled.',
  'Gas, flame, big-sound-sensor and small-sound-sensor reuse the original upstream ADC handlers on Uno only: VCC requires 5V, GND requires ground and AOUT requires A0–A5. Original control keys are gasLevel (0–1023, default 100), intensity (0–1023, default 0) and soundLevel (0–1023, default 512). Gas and sound map linearly to 0–5V; flame intensity maps inversely from 5V to 0V. DOUT only observes GPIO for the indicator; no threshold/comparator output, calibrated concentration or microphone waveform is generated. The elements have no built-in value control; absent properties use these defaults.',
  'Analog joystick reuses the original upstream Uno handler with VCC on 5V, GND on ground and VERT/HORZ on distinct A0–A5 pins. Optional SEL must use a separate digital-capable GPIO; button events drive active-low input. Element xValue/yValue directions (−1–1) map to 0–5V, default center 2.5V; original panel xAxis/yAxis controls (−512–512) use the upstream (axis + 512)/1023 scaling. Other boards and buzzer/audio integration are not enabled by this batch.',
  'PIR reuses the original upstream digital model on Uno only: VCC requires 5V, GND requires ground and OUT requires a digital-capable GPIO. Click or trigger: true starts/restarts a three-second browser-wall-clock HIGH pulse; it is not timed in guest cycles. Slide switches use the original rail-selected digital handler on Uno/Nano/Mega: pin 1 requires ground, pin 3 requires 5V and pin 2 requires a digital-capable GPIO. Open contacts and contact bounce are not modeled.',
  'The passive 4×4 membrane keypad reuses the original upstream matrix-keypad line engine on Uno only. R1–R4 and C1–C4 require eight distinct D2–D13 GPIOs (D0/D1 reserved for Serial), with no VCC/GND. Guest-cycle pad changes support row-first and column-first scanning with INPUT_PULLUP and released inactive outputs. The matrix model includes ghosting; contact bounce and electrical current are not modeled. Removing/replacing the element or changing its column count stops the runtime to clear queued edges and held pads.',
]
const SPI_LIMITATION = 'Only the 8-pin SSD1306 SPI path is enabled, using the original upstream model and existing Uno AVR SPI controller: CLK/SCK requires D13, DATA/MOSI requires D11, and CS/DC require distinct GPIOs. Protocol is selected by the actual protocol property or, when absent, a GPIO-connected CS. RST is optional and must use a separate GPIO when wired; the upstream SPI model does not emulate the RST pad. SD and MFRC522 SPI integration remain deferred.'

export function connectedEndpoints(project: HardwareProject, endpoint: WireEndpoint): WireEndpoint[] {
  const key = (pin: WireEndpoint) => `${pin.component}:${pin.pin}`
  const visited = new Map<string, WireEndpoint>()
  const queue = [endpoint]
  while (queue.length) {
    const next = queue.shift()!
    if (visited.has(key(next))) continue
    visited.set(key(next), next)
    for (const wire of project.wires) {
      if (key(wire.from) === key(next)) queue.push(wire.to)
      if (key(wire.to) === key(next)) queue.push(wire.from)
    }
    const part = project.components.find(component => component.id === next.component)
    if (part?.type === 'resistor') queue.push({ component: part.id, pin: next.pin === '1' ? '2' : '1' })
  }
  return [...visited.values()]
}

export function boardPin(board: string, name: string): number | null {
  if (ESP_BOARDS.has(board)) {
    const chip = espChip(board)
    if (name === 'TX' || name === 'TX0') return chip === 'esp32c3' ? 21 : 43
    if (name === 'RX' || name === 'RX0') return chip === 'esp32c3' ? 20 : 44
    // Built-in LEDs are addressable RGB devices, not plain digital LEDs.
    if (name === 'LED_BUILTIN') return chip === 'esp32c3' ? 8 : 48
    if (/^(?:GPIO|GP|D)?\d+$/.test(name)) {
      const pin = Number(name.replace(/^(?:GPIO|GP|D)/, ''))
      return espPinExists(chip, pin) ? pin : null
    }
    return null
  }
  if (PICO_BOARDS.has(board)) {
    if (name === 'LED_BUILTIN') return board === 'pi-pico' ? 25 : null
    if (name === 'TX') return 0
    if (name === 'RX') return 1
    if (/^A[0-3]$/.test(name)) return 26 + Number(name.slice(1))
    if (/^(?:GP|GPIO|D)?(?:[0-9]|[12][0-9])$/.test(name)) return Number(name.replace(/^(?:GPIO|GP|D)/, ''))
    return null
  }
  if (!AVR_BOARDS.has(board)) return null
  if (name === 'TX' || name === 'TX0') return 1
  if (name === 'RX' || name === 'RX0') return 0
  const mega = board === 'arduino-mega'
  if (name === 'SDA') return mega ? 20 : 18
  if (name === 'SCL') return mega ? 21 : 19
  if (!mega && /^A[45]\.2$/.test(name)) return 14 + Number(name[1])
  if (/^(?:D)?\d+$/.test(name)) {
    const pin = Number(name.replace('D', ''))
    return pin >= 0 && pin < (mega ? 54 : 14) ? pin : null
  }
  if (/^A\d+$/.test(name)) {
    const pin = Number(name.slice(1))
    return pin >= 0 && pin < (mega ? 16 : 6) ? (mega ? 54 : 14) + pin : null
  }
  return null
}

export function unoPin(name: string): number | null { return boardPin('arduino-uno', name) }

function channelName(board: string, pin: number): string | null {
  if (!Number.isInteger(pin) || pin < 0) return null
  if (ESP_BOARDS.has(board)) return espPinExists(espChip(board), pin) ? `GPIO${pin}` : null
  if (PICO_BOARDS.has(board)) return pin < 30 ? `GP${pin}` : null
  const digital = board === 'arduino-mega' ? 54 : 14
  const analog = board === 'arduino-mega' ? 16 : 6
  return pin < digital ? `D${pin}` : pin < digital + analog ? `A${pin - digital}` : null
}

function artifactPayload(artifact: RuntimeArtifact, legacy: 'hex' | 'bin'): string {
  if (artifact.program !== undefined && typeof artifact.program !== 'string') throw new Error('Compiler artifact program must be text.')
  const current = artifact.program
  const old = artifact[legacy]
  if (current && old && current !== old) throw new Error(`Compiler artifact program conflicts with ${legacy}. Compile again.`)
  const payload = current ?? old
  if (typeof payload !== 'string' || !payload.trim()) throw new Error(`Compiler artifact is missing its ${legacy === 'hex' ? 'Intel HEX' : 'base64 binary'} program.`)
  return payload
}

export function validateRuntimeArtifact(project: HardwareProject, artifact: RuntimeArtifact): string {
  if (!AVR_BOARDS.has(project.board) && !PICO_BOARDS.has(project.board) && !ESP_BOARDS.has(project.board)) throw new Error(`Unsupported browser simulation board: ${project.board}.`)
  if (artifact.board !== project.board) throw new Error('Firmware artifact board does not match the selected board.')
  if (artifact.source_revision !== project.firmware.revision) throw new Error('Firmware artifact is stale. Compile the current project first.')
  if (AVR_BOARDS.has(project.board)) {
    if (artifact.format !== 'hex') throw new Error(`${project.board} requires an Intel HEX artifact, not ${artifact.format}.`)
    const payload = artifactPayload(artifact, 'hex')
    const lines = payload.trim().split(/\r?\n/).map(line => line.trim()).filter(Boolean)
    if (!lines.length || !lines.every(line => /^:[0-9a-f]+$/i.test(line) && line.length === 11 + Number.parseInt(line.slice(1, 3), 16) * 2 && verifyHexChecksum(line)) || !lines.some(line => line.slice(7, 9) === '00') || lines.at(-1)?.toUpperCase() !== ':00000001FF') throw new Error('Compiler artifact is not valid Intel HEX.')
    return payload
  }
  if (ESP_BOARDS.has(project.board)) {
    const payload = artifactPayload(artifact, 'bin')
    validateEspArtifact(artifact, payload)
    return payload
  }
  if (artifact.format !== 'bin') throw new Error(`${project.board} requires a raw flash bin artifact, not ${artifact.format}; UF2 is not supported by this loader.`)
  if (artifact.encoding !== 'base64' || artifact.load_address !== 0x10000000) throw new Error('Pico binary must use base64 encoding at flash address 0x10000000.')
  const payload = artifactPayload(artifact, 'bin')
  if (!/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(payload)) throw new Error('Pico compiler artifact is not valid base64.')
  const decoded = atob(payload)
  if (decoded.length < 264 || decoded.length > 2 * 1024 * 1024 || artifact.size_bytes !== decoded.length) throw new Error('Pico binary size is invalid or does not match size_bytes.')
  const word = (offset: number) => (decoded.charCodeAt(offset) | decoded.charCodeAt(offset + 1) << 8 | decoded.charCodeAt(offset + 2) << 16 | decoded.charCodeAt(offset + 3) << 24) >>> 0
  const stack = word(256)
  const entry = word(260)
  if (stack < 0x20000000 || stack > 0x20042000 || !(entry & 1) || entry < 0x10000100 || entry >= 0x10200000) throw new Error('Pico binary contains an invalid RP2040 flash vector table.')
  return payload
}

export class HardwareRuntime {
  private simulator: Simulator | null = null
  private project: HardwareProject | null = null
  private socket: WebSocket | null = null
  private artifactId: string | null = null
  private artifact: RuntimeArtifact | null = null
  private serial = ''
  private androidLine = ''
  private serialLink: unknown = null
  private timer: ReturnType<typeof setInterval> | null = null
  private disposed = false
  private startupVersion = 0
  private queue: Promise<void> = Promise.resolve()
  private elements = new Map<string, HTMLElement>()
  private cleanups: (() => void)[] = []
  private peripheralParts: VelxioParts | null = null
  private virtualDisplay: EspVirtualDisplay | null = null
  private virtualDisplayEnabled = false
  private inputCleanups = new Map<string, () => void>()
  private liveComponentValues = new Map<string, Record<string, unknown>>()
  private samples: (DigitalSample | undefined)[] = new Array(SAMPLE_CAPACITY)
  private sampleStart = 0
  private sampleCount = 0
  private droppedSamples = 0
  private listeners = new Set<(snapshot: InstrumentationSnapshot) => void>()
  private onResults: (results: RuntimeResults) => void
  private onConnection: ((status: string) => void) | null = null
  private onProject: ((project: HardwareProject) => void) | null = null
  private reconnectAttempts = 0
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null
  private heartbeatTimer: ReturnType<typeof setInterval> | null = null
  private lastActivity = 0
  private expectedRunning = false
  private stopReason: string | null = null
  private lastCycles = 0
  private lastProgressAt = 0
  private hiddenSince: number | null = null
  private wallTimeGapMs = 0
  private diagnostics = new RuntimeDiagnostics()
  private diagnosticsSentAt = 0
  private visibilityHandler: (() => void) | null = null

  constructor(onResults: (results: RuntimeResults) => void) { this.onResults = onResults }

  private publish() {
    this.updateElements()
    this.onResults(this.results())
    if (this.listeners.size) {
      const snapshot = this.getInstrumentation()
      for (const listener of this.listeners) listener(snapshot)
    }
  }

  // Hosted backends drop runtime sockets for reasons that have nothing to do with a
  // second tab: deploys, free-plan spin-down, proxy restarts and network changes.
  // Those are retried with capped backoff; a real owner (4410/4409) is never fought.
  connect(project: HardwareProject, onConnection: (status: string) => void, onProject: (project: HardwareProject) => void) {
    if (this.disposed) throw new Error('Runtime has been disposed.')
    if (this.project && this.project.id !== project.id) this.stop()
    this.project = project
    this.onConnection = onConnection
    this.onProject = onProject
    this.reconnectAttempts = 0
    this.clearReconnect()
    this.diagnostics.info('connect', `board=${project.board} revision=${project.revision}`)
    installDiagnosticsHook(() => this.diagnosticsSnapshot())
    if (!this.visibilityHandler) {
      this.visibilityHandler = () => {
        if (this.disposed) return
        if (document.hidden) {
          this.hiddenSince = Date.now()
          this.diagnostics.info('tab-hidden', this.expectedRunning ? 'a run is active; guest time will pause' : undefined)
          return
        }
        // Background time is not evidence of a dead socket: timers were throttled.
        // Grant a full timeout window, then recover if the socket really died while
        // the tab was hidden.
        this.lastActivity = Date.now()
        if (this.hiddenSince !== null) {
          if (this.expectedRunning) this.wallTimeGapMs = Date.now() - this.hiddenSince
          this.diagnostics.info('tab-visible', `hidden ${Date.now() - this.hiddenSince}ms, guest time paused`)
          this.hiddenSince = null
        }
        // The loop resumes where it stopped; give it a fresh progress window.
        this.lastProgressAt = Date.now()
        if (!this.socket || this.socket.readyState !== WebSocket.OPEN) this.reconnectNow()
      }
      document.addEventListener('visibilitychange', this.visibilityHandler)
    }
    this.openSocket()
  }

  /**
   * Why the workspace will not let the user run. A disabled Run button used to leave no
   * trace anywhere, which is indistinguishable from "the app is broken"; record the
   * reason once per distinct value and report it.
   */
  noteRunBlocked(reason: string) {
    if (reason === this.lastRunBlocker) return
    this.lastRunBlocker = reason
    if (!reason) { this.diagnostics.info('run-unblocked'); return }
    this.diagnostics.warn('run-blocked', reason)
    this.reportDiagnostics(true)
  }

  private lastRunBlocker = ''

  /** A copyable account of this session: what happened and why. */
  diagnosticsSnapshot() {
    return this.diagnostics.snapshot({
      project: this.project?.id ?? null, board: this.project?.board ?? null,
      connection: this.connectionStatus, progress: this.lastProgressVerdict,
      running: this.simulator?.isRunning() ?? false, stop_reason: this.stopReason,
      reconnect_attempts: this.reconnectAttempts, wall_time_gap_ms: this.wallTimeGapMs,
      cycles: this.simulator?.getCurrentCycles() ?? 0,
      run_blocker: this.lastRunBlocker || null,
    })
  }

  private connectionStatus = 'Disconnected'
  private lastProgressVerdict = 'stopped'

  /** Send the recent problems (or everything when forced) to the backend log. */
  private reportDiagnostics(force = false) {
    const project = this.project
    if (!project || (this.disposed && !force)) return
    const now = Date.now()
    // One report per 5 s at most, except when a failure forces one.
    if (!force && now - this.diagnosticsSentAt < 5_000) return
    this.diagnosticsSentAt = now
    const events = force ? this.diagnostics.recent(30) : this.diagnostics.problems()
    if (!events.length) return
    const snapshot = this.diagnosticsSnapshot()
    void reportBrowserDiagnostics(project, { summary: snapshot.summary, events: events as never })
  }

  reconnectNow() {
    if (this.disposed) return
    this.reconnectAttempts = 0
    this.openSocket()
  }

  private clearReconnect() {
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer)
    this.reconnectTimer = null
  }

  private closeSocket() {
    const socket = this.socket
    this.socket = null
    if (!socket) return
    socket.onopen = null
    socket.onmessage = null
    socket.onclose = null
    socket.onerror = null
    try { socket.close() } catch { /* The host already closed it. */ }
  }

  private openSocket() {
    if (this.disposed || !this.project) return
    this.clearReconnect()
    this.stopHeartbeat()
    this.closeSocket()
    const project = this.project
    const socket = new WebSocket(runtimeUrl(project))
    this.socket = socket
    this.connectionStatus = this.reconnectAttempts ? 'Reconnecting' : 'Connecting'
    this.onConnection?.(this.connectionStatus)
    if (this.reconnectAttempts) this.diagnostics.info('socket-retry', `attempt ${this.reconnectAttempts}`)
    socket.onmessage = event => {
      if (this.disposed || this.socket !== socket) return
      this.lastActivity = Date.now()
      let message: {
        type: string
        project_id?: string
        id: string
        name: string
        args?: {
          project?: HardwareProject
          artifact?: RuntimeArtifact
          pin?: string
          sample_limit?: number
          component_id?: string
          values?: Record<string, unknown>
          action?: 'press' | 'release' | 'click' | 'rotate_cw' | 'rotate_ccw' | 'keypad_press' | 'dial_digit'
          hold_ms?: number
          steps?: number
          key?: string
          digit?: number
          data?: string
          append_newline?: boolean
        }
      }
      try { message = JSON.parse(event.data) } catch { return }
      if (message.type === 'runtime_connected') {
        this.reconnectAttempts = 0
        this.connectionStatus = 'Connected'
        this.onConnection?.('Connected')
        this.diagnostics.info('socket-open')
        this.startHeartbeat()
        return
      }
      if (message.type === 'pong') return
      if (message.type !== 'command' || !message.id || message.project_id !== project.id) return
      // A stop must cancel a worker startup before its queued acknowledgement.
      if (message.name === 'stop_simulation' && this.simulator instanceof EspEmulator) this.stop()
      this.queue = this.queue.then(async () => {
        if (this.disposed) return
        try {
          if (message.name === 'run_simulation') {
            if (!message.args?.project || !message.args.artifact) throw new Error('Runtime command is missing its canonical project or compiled program.')
            const snapshot = { ...message.args.project, runtime_token: project.runtime_token }
            this.onProject?.(snapshot)
            await this.run(snapshot, message.args.artifact)
          } else if (message.name === 'stop_simulation') {
            this.stop()
          } else if (message.name === 'stimulate_component') {
            if (!message.args?.component_id) throw new Error('stimulate_component requires component_id.')
            await this.stimulateComponent({
              component_id: message.args.component_id,
              values: message.args.values,
              action: message.args.action,
              hold_ms: message.args.hold_ms,
              steps: message.args.steps,
              key: message.args.key,
              digit: message.args.digit,
            })
          } else if (message.name === 'send_serial') {
            if (typeof message.args?.data !== 'string') throw new Error('send_serial requires a string data payload.')
            const payload = message.args.append_newline === false ? message.args.data : `${message.args.data}\n`
            this.sendSerial(payload)
          } else if (message.name !== 'read_simulation_results') {
            throw new Error(`Unsupported runtime command: ${message.name}`)
          }
          const result = this.results(message.args?.pin, message.args?.sample_limit)
          this.publish()
          if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: 'ack', id: message.id, ok: true, result }))
        } catch (error) {
          if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: 'ack', id: message.id, ok: false, error: error instanceof Error ? error.message : 'Emulator failed.' }))
        }
      })
    }
    socket.onclose = event => {
      if (this.socket !== socket) return
      this.socket = null
      this.stopHeartbeat()
      // The emulator runs locally: losing the control channel must not kill a run
      // the user is watching. Only the relay goes away, and a reconnect restores it.
      // (This used to call simulator.stop(), so any blip froze the circuit.)
      if (this.disposed) return
      this.handleClose(event.code)
    }
    socket.onerror = () => {
      if (!this.disposed && this.socket === socket && !this.reconnectAttempts) this.onConnection?.('Connection failed')
    }
    this.ensureTimer()
  }

  private handleClose(code: number) {
    const decision = connectionStatusForClose(code)
    this.connectionStatus = decision.status
    const line = `code=${code} status=${decision.status} retry=${decision.retry}`
    if (decision.retry) this.diagnostics.warn('socket-close', line)
    else this.diagnostics.error('socket-close', line)
    this.reportDiagnostics(true)
    // Only an ownership conflict stops the local run: another tab took this project
    // over, so continuing here would fight it. Every transport failure keeps running.
    if (decision.stopEmulator && this.expectedRunning) {
      this.stop('Another tab took over this project runtime, so this simulation stopped.')
      return
    }
    this.onConnection?.(decision.status)
    this.publish()
    if (decision.retry) this.scheduleReconnect()
  }

  private scheduleReconnect() {
    if (this.disposed || this.reconnectTimer) return
    this.reconnectAttempts += 1
    if (this.reconnectAttempts > MAX_RECONNECT_ATTEMPTS) { this.onConnection?.('Disconnected'); this.publish(); return }
    this.onConnection?.(this.reconnectAttempts === 1 ? 'Reconnecting' : `Reconnecting (attempt ${this.reconnectAttempts})`)
    this.publish()
    const delay = Math.min(1000 * 2 ** (this.reconnectAttempts - 1), 15_000)
    this.reconnectTimer = setTimeout(() => { this.reconnectTimer = null; this.openSocket() }, delay)
  }

  // Application-level heartbeat: it keeps a sleeping free instance awake while the
  // workspace is open, and it detects a socket a proxy killed without a close frame.
  private startHeartbeat() {
    if (this.heartbeatTimer) return
    this.lastActivity = Date.now()
    this.heartbeatTimer = setInterval(() => {
      if (this.disposed) return
      const socket = this.socket
      const action = heartbeatAction({
        hidden: document.hidden, socketOpen: socket?.readyState === WebSocket.OPEN,
        now: Date.now(), lastActivity: this.lastActivity,
      }, HEARTBEAT_TIMEOUT_MS)
      if (action === 'drop') { this.dropSocket(); return }
      if (action !== 'ping' || !socket) return
      try { socket.send(JSON.stringify({ type: 'ping' })) } catch { this.dropSocket() }
    }, HEARTBEAT_INTERVAL_MS)
  }

  private stopHeartbeat() {
    if (this.heartbeatTimer) clearInterval(this.heartbeatTimer)
    this.heartbeatTimer = null
  }

  // A socket killed by an idle proxy often never fires `close` on its own.
  private dropSocket() {
    this.diagnostics.warn('heartbeat-drop', `no message for ${Date.now() - this.lastActivity}ms`)
    this.stopHeartbeat()
    this.closeSocket()
    // Reconnect the relay only; the emulator keeps running.
    if (!this.disposed) this.scheduleReconnect()
  }

  private ensureTimer() {
    if (!this.timer) this.timer = setInterval(() => {
      // State transitions publish explicitly. Sampling an idle runtime only rebuilt
      // results and re-rendered the workspace ~6.7 times a second.
      if (!this.simulator?.isRunning() && !this.expectedRunning) return
      this.sampleProgress()
      this.detectHalt()
      this.publish()
    }, 150)
  }

  // Guest time only advances while frames run, so "is it running" has to be measured by
  // cycles moving, not by the loop flag alone.
  private sampleProgress() {
    const cycles = this.simulator?.getCurrentCycles() ?? 0
    if (cycles > this.lastCycles) {
      this.lastCycles = cycles
      this.lastProgressAt = Date.now()
    }
    const verdict = progressVerdict({ expectedRunning: this.expectedRunning,
      emulatorRunning: this.simulator?.isRunning() ?? false,
      hidden: typeof document !== 'undefined' && document.hidden,
      now: Date.now(), lastProgressAt: this.lastProgressAt }, PROGRESS_GRACE_MS)
    if (verdict !== this.lastProgressVerdict) {
      this.lastProgressVerdict = verdict
      if (verdict === 'stalled') {
        this.diagnostics.warn('emulator-stalled', `no guest cycles for ${Date.now() - this.lastProgressAt}ms`)
        this.reportDiagnostics(true)
      } else this.diagnostics.info('progress', verdict)
    }
    // A periodic proof of life, so a later failure in the log has context.
    if (this.expectedRunning && Date.now() - this.diagnosticsSentAt > 300_000) {
      this.diagnostics.info('alive', `cycles=${cycles} progress=${verdict} hidden=${typeof document !== 'undefined' && document.hidden}`)
      this.reportDiagnostics(true)
    }
  }

  // The vendored AVR loop catches its own exceptions, calls stop() and only logs to
  // the console, so a peripheral bug froze the circuit with no explanation. Turn
  // that into a visible, attributable stop reason.
  private detectHalt() {
    if (!this.expectedRunning || this.disposed) return
    const simulator = this.simulator
    if (simulator?.isRunning()) return
    this.expectedRunning = false
    const detail = simulator instanceof AVRSimulator ? simulator.lastHaltReason() : null
    this.stopReason = detail
      ? `The emulator halted: ${detail}. Press Run to start it again.`
      : 'The emulator halted unexpectedly. Press Run to start it again.'
    this.diagnostics.error('emulator-halt', detail ?? 'no reason reported by the simulator')
    this.reportDiagnostics(true)
    this.releaseAttachments()
  }

  registerElement(id: string, element: HTMLElement | null) {
    if (this.elements.get(id) === element) return
    const simulator = this.simulator
    const part = this.project?.components.find(part => part.id === id)
    // Upstream leases cannot cancel edges already queued or release a held matrix pad.
    if (this.elements.has(id) && simulator instanceof AVRSimulator && simulator.isRunning()
      && (part?.type === 'membrane-keypad' || ((part?.type === 'hc-sr04' || part?.type === 'dht22')
        && Number.isFinite(simulator.lineHub().cyclesUntilNextEdge(simulator.getCurrentCycles()))))) {
      this.stop('A timed peripheral changed, so the simulation stopped to clear its queued edges. Press Run again.')
    }
    this.peripheralParts?.release(id)
    this.virtualDisplay?.release(id)
    this.inputCleanups.get(id)?.()
    this.inputCleanups.delete(id)
    if (element) {
      this.elements.set(id, element)
      if (this.simulator?.isRunning()) {
        const part = this.project?.components.find(part => part.id === id)
        if (part) this.peripheralParts?.attach(part, element)
        if (part && this.virtualDisplayEnabled && isEspVirtualDisplayType(part.type)) this.virtualDisplay?.attach(id, element)
        this.attachInputs(id)
      }
    } else this.elements.delete(id)
  }

  updateProject(project: HardwareProject) {
    const previous = this.project
    // This is called by the 2 s project poll as well as by commands, so it must never
    // stop a run: a background refresh is not a user action, and the server's copy can
    // legitimately differ while it catches up. The loaded build only changes when a new
    // run replaces it (run() stops the previous simulator first), so there is nothing to
    // guard here. Peripheral properties are still applied live.
    this.project = project
    for (const part of project.components) {
      const old = previous?.components.find(component => component.id === part.id)
      if (!old || JSON.stringify(old.properties) !== JSON.stringify(part.properties)) this.updateComponentProperties(part.id, part.properties)
    }
    // The idle timer no longer republishes, so reflect project changes here.
    this.publish()
  }

  updateComponentProperties(id: string, properties: Record<string, unknown>) {
    const element = this.elements.get(id)
    if (this.project?.components.find(part => part.id === id)?.type === 'membrane-keypad'
      && String(properties.columns ?? '4') !== String((element as HTMLElement & { columns?: string } | undefined)?.columns ?? '4')) {
      this.stop('The keypad column count changed, so the simulation stopped. Press Run again.')
    }
    if (element) Object.assign(element, properties)
    this.peripheralParts?.update(id, properties, element)
  }

  getLiveComponentValues(id: string): Record<string, unknown> | undefined {
    return this.liveComponentValues.get(id)
  }

  applyLiveValues(id: string, values: Record<string, unknown>) {
    const persistent = Object.fromEntries(
      Object.entries(values).filter(([key]) => key !== 'trigger' && key !== 'toggle' && key !== 'send'),
    )
    if (Object.keys(persistent).length > 0) {
      this.liveComponentValues.set(id, { ...(this.liveComponentValues.get(id) ?? {}), ...persistent })
    }
    const element = this.elements.get(id)
    if (this.peripheralParts) {
      this.peripheralParts.dispatchLiveValues(id, values, element)
      this.publish()
      return
    }
    if (element && Object.keys(persistent).length > 0) {
      Object.assign(element, persistent)
      const type = this.project?.components.find(part => part.id === id)?.type
      if ((type === 'potentiometer' || type === 'slide-potentiometer') && 'value' in values) {
        element.dispatchEvent(new Event('input', { bubbles: true }))
      } else if ((type === 'slide-switch' && 'value' in values) || (type === 'dip-switch-8' && 'values' in values)) {
        element.dispatchEvent(new Event('input', { bubbles: true }))
        element.dispatchEvent(new Event('change', { bubbles: true }))
      }
    }
  }

  resetLiveComponentValues(id: string, defaults: Record<string, unknown>) {
    this.liveComponentValues.delete(id)
    this.applyLiveValues(id, defaults)
  }

  dispatchElementEvent(id: string, eventName: string, detail?: Record<string, unknown>, count = 1) {
    const element = this.elements.get(id) as (HTMLElement & { pressed?: boolean }) | undefined
    if (!element) return
    if (eventName === 'button-press') element.pressed = true
    if (eventName === 'button-release') element.pressed = false
    const total = Math.max(1, Math.min(20, count))
    for (let i = 0; i < total; i++) {
      element.dispatchEvent(new CustomEvent(eventName, { detail, bubbles: true }))
    }
  }

  pressKeypadKey(id: string, key: string) {
    const element = this.elements.get(id) as (HTMLElement & { keys?: string[]; keyStrokeDown?: (k: string) => void }) | undefined
    if (!element) return
    if (typeof element.keyStrokeDown === 'function') {
      element.keyStrokeDown(key)
      return
    }
    const keys = element.keys ?? ['1', '2', '3', 'A', '4', '5', '6', 'B', '7', '8', '9', 'C', '*', '0', '#', 'D']
    const idx = keys.indexOf(key)
    if (idx >= 0) {
      element.dispatchEvent(new CustomEvent('button-press', { detail: { key, row: Math.floor(idx / 4), column: idx % 4 }, bubbles: true }))
    }
  }

  releaseKeypadKey(id: string, key: string) {
    const element = this.elements.get(id) as (HTMLElement & { keys?: string[]; keyStrokeUp?: (k: string) => void }) | undefined
    if (!element) return
    if (typeof element.keyStrokeUp === 'function') {
      element.keyStrokeUp(key)
      return
    }
    const keys = element.keys ?? ['1', '2', '3', 'A', '4', '5', '6', 'B', '7', '8', '9', 'C', '*', '0', '#', 'D']
    const idx = keys.indexOf(key)
    if (idx >= 0) {
      element.dispatchEvent(new CustomEvent('button-release', { detail: { key, row: Math.floor(idx / 4), column: idx % 4 }, bubbles: true }))
    }
  }

  dialRotaryDigit(id: string, digit: number) {
    const element = this.elements.get(id)
    if (!element) return
    element.dispatchEvent(new CustomEvent('dial-start', { bubbles: true }))
    element.dispatchEvent(new CustomEvent('dial-end', { detail: { digit }, bubbles: true }))
  }

  async stimulateComponent(args: {
    component_id: string
    values?: Record<string, unknown>
    action?: 'press' | 'release' | 'click' | 'rotate_cw' | 'rotate_ccw' | 'keypad_press' | 'dial_digit'
    hold_ms?: number
    steps?: number
    key?: string
    digit?: number
  }) {
    if (!this.simulator?.isRunning()) {
      throw new Error('Simulation is not running. Start the simulation before driving component inputs.')
    }
    const id = args.component_id
    if (!this.project?.components.some(part => part.id === id)) {
      throw new Error(`Unknown component id: ${id}.`)
    }
    if (args.values && Object.keys(args.values).length > 0) {
      this.applyLiveValues(id, args.values)
    }
    const holdMs = Math.min(Math.max(Math.round(args.hold_ms ?? 90), 20), 2000)
    switch (args.action) {
      case 'press':
        this.dispatchElementEvent(id, 'button-press', { pressed: true })
        break
      case 'release':
        this.dispatchElementEvent(id, 'button-release', { pressed: false })
        break
      case 'click':
        this.dispatchElementEvent(id, 'button-press', { pressed: true })
        await new Promise(resolve => setTimeout(resolve, holdMs))
        if (this.simulator?.isRunning()) {
          this.dispatchElementEvent(id, 'button-release', { pressed: false })
        }
        break
      case 'rotate_cw':
        this.dispatchElementEvent(id, 'rotate-cw', undefined, args.steps ?? 1)
        break
      case 'rotate_ccw':
        this.dispatchElementEvent(id, 'rotate-ccw', undefined, args.steps ?? 1)
        break
      case 'keypad_press':
        if (!args.key) throw new Error('keypad_press requires key (e.g. "1", "#", "A").')
        this.pressKeypadKey(id, args.key)
        await new Promise(resolve => setTimeout(resolve, holdMs))
        if (this.simulator?.isRunning()) {
          this.releaseKeypadKey(id, args.key)
        }
        break
      case 'dial_digit':
        if (typeof args.digit !== 'number' || !Number.isInteger(args.digit) || args.digit < 0 || args.digit > 9) {
          throw new Error('dial_digit requires an integer digit 0..9.')
        }
        this.dialRotaryDigit(id, args.digit)
        break
      case undefined:
        break
    }
  }

  private releaseAttachments() {
    this.peripheralParts?.releaseAll()
    for (const cleanup of this.inputCleanups.values()) cleanup()
    this.inputCleanups.clear()
    this.liveComponentValues.clear()
    this.cleanups.forEach(cleanup => cleanup())
    this.cleanups = []
    activeRuntimes.delete(this)
  }

  async run(project: HardwareProject, artifact: RuntimeArtifact) {
    if (this.disposed) throw new Error('Runtime has been disposed.')
    const payload = validateRuntimeArtifact(project, artifact)
    this.diagnostics.info('run-start', `board=${project.board} artifact=${artifact.id} format=${artifact.format} r${artifact.source_revision}`)
    for (const runtime of activeRuntimes) if (runtime !== this) runtime.stop('Another simulation started in this browser.')
    const startupVersion = ++this.startupVersion
    this.simulator?.stop()
    this.releaseAttachments()
    this.peripheralParts = null
    this.project = project
    this.stopReason = null
    this.serial = ''
    this.androidLine = ''
    this.serialLink = null
    this.artifactId = artifact.id
    this.artifact = { ...artifact }
    this.resetSamples()
    // Only firmware that actually speaks the frame protocol opts into the
    // virtual display; arbitrary ESP sketches never see an injected byte.
    this.virtualDisplay = null
    this.virtualDisplayEnabled = ESP_BOARDS.has(project.board) && hasEspVirtualDisplayOled(project) && firmwareUsesEspVirtualDisplay(artifact)
    if (this.virtualDisplayEnabled) {
      this.virtualDisplay = new EspVirtualDisplay()
      for (const part of project.components) {
        if (!isEspVirtualDisplayType(part.type)) continue
        const element = this.elements.get(part.id)
        if (element) this.virtualDisplay.attach(part.id, element)
      }
    }
    const simulator: Simulator = ESP_BOARDS.has(project.board) ? new EspEmulator(espChip(project.board)) : PICO_BOARDS.has(project.board) ? new RP2040Simulator(new PinManager()) : new AVRSimulator(new PinManager(), project.board === 'arduino-mega' ? 'mega' : 'uno')
    this.simulator = simulator
    activeRuntimes.add(this)
    const previousSerial = simulator.onSerialData
    const appendSerial = (text: string) => {
      if (this.simulator !== simulator || this.disposed) return
      let visible = ''
      for (const char of text) {
        if (char === '\n') {
          const line = `${this.androidLine}\n`
          this.androidLine = ''
          const direction = line.match(/^\s*WUANDROID:(UP|DOWN|LEFT|RIGHT|OK)\s*$/)?.[1]
          if (direction) void this.forwardAndroidInput(direction, simulator)
          else visible += line
          continue
        }
        this.androidLine += char
        // A line that never terminates is ordinary serial output, not a
        // control marker; flush it so the monitor cannot lose it.
        if (this.androidLine.length > 64) {
          visible += this.androidLine
          this.androidLine = ''
        }
      }
      if (visible) this.serial = (this.serial + visible).slice(-65536)
    }
    let frameParser: EspFrameParser | null = null
    let handshakeHelloIndex = -1
    if (this.virtualDisplayEnabled && simulator instanceof EspEmulator) {
      frameParser = new EspFrameParser(
        bytes => this.virtualDisplay?.renderFrame(bytes),
        text => appendSerial(text),
      )
    }
    const captureSerial = (char: string, uart?: number) => {
      previousSerial?.(char, uart)
      if (this.simulator !== simulator || this.disposed || (uart !== undefined && uart !== 0)) return
      if (frameParser) {
        frameParser.consume(char)
        // Boot-byte injection can be lost if the guest has not configured the
        // UART yet. The serial marker gives the firmware one more chance to
        // enter virtual-display mode before it initializes I2C. Track the marker
        // by index so a guest reboot receives the handshake again.
        const helloIndex = this.serial.indexOf('Hello World from ESP32-S3', handshakeHelloIndex + 1)
        if (helloIndex >= 0 && helloIndex !== handshakeHelloIndex) {
          handshakeHelloIndex = helloIndex
          try { simulator.injectByte?.(0x56) } catch { /* a late byte is harmless */ }
        }
      } else appendSerial(char)
    }
    simulator.onSerialData = captureSerial
    const previousBaud = simulator.onBaudRateChange
    const captureBaud: Simulator['onBaudRateChange'] = (baud, link) => {
      previousBaud?.(baud, link)
      if (this.simulator === simulator && !this.disposed) this.serialLink = link
    }
    simulator.onBaudRateChange = captureBaud
    this.cleanups.push(() => {
      if (simulator.onSerialData === captureSerial) simulator.onSerialData = previousSerial
      if (simulator.onBaudRateChange === captureBaud) simulator.onBaudRateChange = previousBaud
    })
    const previousEdge = simulator.onPinChangeWithTime
    const capture = (pin: number, level: boolean, timeMs: number) => {
      previousEdge?.(pin, level, timeMs)
      if (this.simulator !== simulator || this.disposed) return
      const name = channelName(project.board, pin)
      if (!name || !Number.isFinite(timeMs) || timeMs < 0) return
      const sample = { pin: name, level, time_ms: timeMs, cycles: Math.round(timeMs * simulator.getClockHz() / 1000) }
      const index = (this.sampleStart + this.sampleCount) % SAMPLE_CAPACITY
      this.samples[index] = sample
      if (this.sampleCount < SAMPLE_CAPACITY) this.sampleCount++
      else { this.sampleStart = (this.sampleStart + 1) % SAMPLE_CAPACITY; this.droppedSamples++ }
    }
    simulator.onPinChangeWithTime = capture
    this.cleanups.push(() => { if (simulator.onPinChangeWithTime === capture) simulator.onPinChangeWithTime = previousEdge })
    try {
      if (simulator instanceof EspEmulator) {
        simulator.onError = () => {
          if (this.disposed || this.simulator !== simulator || this.startupVersion !== startupVersion) return
          this.releaseAttachments()
          this.publish()
        }
        this.cleanups.push(() => { simulator.onError = null })
        const loading = simulator.loadBinary(payload, this.project.id)
        this.ensureTimer()
        this.publish()
        await loading
        if (this.disposed || this.simulator !== simulator || this.startupVersion !== startupVersion) throw new Error('ESP startup was cancelled.')
        this.publish()
      } else if (simulator instanceof RP2040Simulator) simulator.loadBinary(payload)
      else if (simulator instanceof AVRSimulator) simulator.loadHex(payload)
      if (simulator instanceof AVRSimulator || simulator instanceof RP2040Simulator) {
        this.peripheralParts = new VelxioParts(project, simulator, () => this.stop('A simulated part needed a restart. Press Run again.'))
        for (const part of project.components) {
          const element = this.elements.get(part.id)
          if (element) this.peripheralParts.attach(part, element)
        }
      }
      this.attachInputs()
      if (simulator instanceof EspEmulator) {
        if (this.virtualDisplayEnabled) {
          try { simulator.injectByte?.(0x56) } catch { /* the serial-marker fallback will retry */ }
        }
        await simulator.start()
      } else simulator.start()
      this.ensureTimer()
      if (!(simulator instanceof EspEmulator)) await new Promise<void>(resolve => requestAnimationFrame(() => resolve()))
      if (this.disposed || this.simulator !== simulator || this.startupVersion !== startupVersion || !simulator.isRunning() || simulator.getCurrentCycles() <= 0) throw new Error('Emulator did not start executing firmware. Keep this browser tab visible.')
      this.stopReason = null
      this.expectedRunning = true
      this.lastCycles = simulator.getCurrentCycles()
      this.lastProgressAt = Date.now()
      this.wallTimeGapMs = 0
      this.lastProgressVerdict = 'running'
      this.diagnostics.info('run-started', `cycles=${simulator.getCurrentCycles()}`)
      this.publish()
    } catch (error) {
      this.diagnostics.error('run-failed', error instanceof Error ? `${error.name}: ${error.message}` : error)
      this.reportDiagnostics(true)
      simulator.stop()
      if (this.simulator === simulator && this.startupVersion === startupVersion) {
        this.releaseAttachments()
        this.publish()
      }
      throw error
    }
  }

  async reset(): Promise<void> {
    if (!this.project || !this.artifact) throw new Error('Compile and load firmware before resetting the simulation.')
    await this.run(this.project, this.artifact)
  }

  // A reason is set when the stop was not requested by the user, so the workspace can
  // explain a frozen circuit instead of silently going idle.
  stop(reason: string | null = null) {
    if (reason) this.diagnostics.warn('stop', reason)
    this.expectedRunning = false
    this.stopReason = reason
    this.startupVersion++
    this.simulator?.stop()
    this.releaseAttachments()
    this.publish()
  }

  getChannels(): string[] {
    if (!this.project || (!AVR_BOARDS.has(this.project.board) && !PICO_BOARDS.has(this.project.board) && !ESP_BOARDS.has(this.project.board))) return []
    const count = this.project.board === 'esp32-s3' ? 49 : this.project.board === 'esp32-c3' ? 22 : PICO_BOARDS.has(this.project.board) ? 30 : this.project.board === 'arduino-mega' ? 70 : 20
    return Array.from({ length: count }, (_, pin) => channelName(this.project!.board, pin)).filter((pin): pin is string => pin !== null)
  }

  readChannel(pin: string): RuntimeChannel {
    const number = this.project ? boardPin(this.project.board, pin) : null
    const manager = this.simulator?.pinManager
    return { pin, level: number !== null && manager ? manager.peekPinState(number) ?? null : null, drive: number !== null && manager ? manager.getPad(number).drive : 'z' }
  }

  getSamples(pin?: string, sinceMs = -Infinity): DigitalSample[] {
    if (!this.sampleCount) return []
    const canonical = pin && this.project ? channelName(this.project.board, boardPin(this.project.board, pin) ?? -1) : pin
    const output: DigitalSample[] = []
    for (let i = 0; i < this.sampleCount; i++) {
      const sample = this.samples[(this.sampleStart + i) % SAMPLE_CAPACITY]!
      if ((!pin || sample.pin === canonical) && sample.time_ms >= sinceMs) output.push({ ...sample })
    }
    // UART edges may be reported ahead of the next GPIO callback.
    return output.sort((a, b) => a.time_ms - b.time_ms)
  }

  private resetSamples() {
    this.samples = new Array(SAMPLE_CAPACITY)
    this.sampleStart = 0
    this.sampleCount = 0
    this.droppedSamples = 0
  }

  clearSamples() { this.resetSamples(); this.publish() }

  getInstrumentation(): InstrumentationSnapshot {
    const clock = this.simulator?.getClockHz() ?? 0
    return {
      board: this.project?.board ?? null, artifact_id: this.artifactId, clock_hz: clock,
      simulated_ms: clock ? (this.simulator?.getCurrentCycles() ?? 0) * 1000 / clock : 0,
      capacity: SAMPLE_CAPACITY, dropped_samples: this.droppedSamples, samples: this.getSamples(),
      channels: this.getChannels().map(pin => this.readChannel(pin)),
    }
  }

  subscribeInstrumentation(listener: (snapshot: InstrumentationSnapshot) => void): () => void {
    if (this.disposed) return () => {}
    this.listeners.add(listener)
    listener(this.getInstrumentation())
    return () => { this.listeners.delete(listener) }
  }

  private boardEndpoints(endpoint: WireEndpoint): WireEndpoint[] {
    if (!this.project) return []
    const boards = new Set(this.project.components.filter(part => part.type === this.project!.board).map(part => part.id))
    return connectedEndpoints(this.project, endpoint).filter(pin => boards.has(pin.component))
  }

  private level(endpoint: WireEndpoint): boolean | null {
    for (const pin of this.boardEndpoints(endpoint)) {
      if (/^GND(?:\.[0-9]+)?$/i.test(pin.pin)) return false
      if (['5V', '3.3V', '3V3', 'VBUS'].includes(pin.pin)) return true
      const number = this.project ? boardPin(this.project.board, pin.pin) : null
      if (number !== null) return this.simulator?.pinManager.peekPinState(number) ?? null
    }
    return null
  }

  /**
   * Resolved electrical level at any component pin, using the same net
   * traversal the 2D view uses.
   *
   * Exposed read-only so a second renderer (the 3D bench) can display live
   * simulation state without duplicating — or diverging from — the electrical
   * model. Returns null when the pin is not connected to a board net.
   */
  pinLevel(component: string, pin: string): boolean | null {
    return this.level({ component, pin })
  }

  /**
   * The live custom element for a component, or null when it is not mounted.
   *
   * Exposed read-only so a second renderer (the 3D bench) can copy the pixels
   * the simulation has already decoded — an SSD1306's `imageData`, a
   * character LCD's `characters`, a TFT's inner canvas. Callers must treat the
   * element as read-only: writing to it would corrupt the simulation.
   */
  elementFor(component: string): HTMLElement | null {
    return this.elements.get(component) ?? null
  }

  private attachInputs(id?: string) {
    if (!this.project || !this.simulator) return
    for (const part of this.project.components.filter(part => (!id || part.id === id) && (part.type === 'pushbutton' || part.type === 'pushbutton-6mm'))) {
      if (this.inputCleanups.has(part.id)) continue
      const element = this.elements.get(part.id)
      if (!element) continue
      const update = (pressed: boolean) => {
        const first = this.boardEndpoints({ component: part.id, pin: '1.l' }).concat(this.boardEndpoints({ component: part.id, pin: '1.r' }))
        const second = this.boardEndpoints({ component: part.id, pin: '2.l' }).concat(this.boardEndpoints({ component: part.id, pin: '2.r' }))
        for (const [signal, rail] of [[first, second], [second, first]]) {
          const ground = rail.some(pin => /^GND(?:\.[0-9]+)?$/i.test(pin.pin))
          const power = rail.some(pin => ['5V', '3.3V', '3V3', 'VBUS'].includes(pin.pin))
          if (!ground && !power) continue
          for (const pin of signal) {
            const number = boardPin(this.project!.board, pin.pin)
            if (number === null || this.simulator?.pinManager.getPad(number).drive !== 'z') continue
            const pull = this.simulator?.pinManager.getPad(number).pull
            const released = this.simulator instanceof EspEmulator ? ground : pull === 1
            this.simulator?.setPinState(number, pressed ? power : released)
          }
        }
      }
      const press = () => update(true)
      const release = () => update(false)
      element.addEventListener('button-press', press)
      element.addEventListener('button-release', release)
      if (this.simulator instanceof EspEmulator) update(false)
      this.inputCleanups.set(part.id, () => { element.removeEventListener('button-press', press); element.removeEventListener('button-release', release) })
    }
  }

  private updateElements() {
    if (!this.project || !this.simulator) return
    for (const part of this.project.components) {
      const element = this.elements.get(part.id) as (HTMLElement & { led13?: boolean; led?: boolean; value?: boolean; brightness?: number }) | undefined
      if (!element) continue
      if (AVR_BOARDS.has(part.type)) element.led13 = this.simulator.pinManager.getPinState(13)
      if (part.type === 'pi-pico') element.led = this.simulator.pinManager.getPinState(25)
      if (part.type === 'led') {
        const lit = this.level({ component: part.id, pin: 'A' }) === true && this.level({ component: part.id, pin: 'C' }) === false
        element.value = lit
        element.brightness = lit ? 1 : 0
      }
    }
  }

  results(pin?: string, sampleLimit = 256): RuntimeResults {
    const simulator = this.simulator
    const cycles = simulator?.getCurrentCycles() ?? 0
    const clock = simulator?.getClockHz() ?? 0
    const pins: RuntimeResults['pins'] = {}
    if (simulator) for (const pin of this.getChannels()) {
      const channel = this.readChannel(pin)
      pins[pin] = { level: channel.level, drive: channel.drive }
    }
    const pico = PICO_BOARDS.has(this.project?.board ?? '')
    const esp = ESP_BOARDS.has(this.project?.board ?? '')
    const espSimulator = simulator instanceof EspEmulator ? simulator : null
    const peripherals = this.peripheralParts?.results(this.elements) ?? {}
    const supportWarnings = Object.entries(peripherals).flatMap(([id, state]) => state.warning ? [`${id}: ${state.warning}`] : [])
    return {
      running: simulator?.isRunning() ?? false, stop_reason: this.stopReason,
      progress: progressVerdict({ expectedRunning: this.expectedRunning, emulatorRunning: simulator?.isRunning() ?? false,
        hidden: typeof document !== 'undefined' && document.hidden, now: Date.now(), lastProgressAt: this.lastProgressAt }, PROGRESS_GRACE_MS),
      wall_time_gap_ms: this.wallTimeGapMs, engine: esp ? 'esp-emulator v0.48.0 / WASM' : pico ? 'Velxio RP2040Simulator / rp2040js' : 'Velxio AVRSimulator / avr8js', artifact_id: this.artifactId,
      ...(esp ? { state: espSimulator?.state ?? 'idle', error: espSimulator?.error ?? null } : {}),
      cycles, simulated_ms: clock ? cycles * 1000 / clock : 0, serial: this.serial, serial_link: simulator instanceof AVRSimulator ? simulator.serialLink() : this.serialLink, pins,
      board: this.project?.board ?? null, clock_hz: clock, channel: pin ? channelName(this.project?.board ?? '', boardPin(this.project?.board ?? '', pin) ?? -1) : null,
      samples: this.getSamples(pin).slice(-Math.min(Math.max(Math.trunc(sampleLimit) || 256, 1), 2048)), sample_capacity: SAMPLE_CAPACITY, dropped_samples: this.droppedSamples,
      peripherals, support_warnings: supportWarnings,
      limitations: [
        esp ? 'Official esp-emulator v0.48.0 WASM executes ESP32-C3 RISC-V or ESP32-S3 Xtensa firmware from a complete merged flash image, booting its embedded ROM. CPU cycles and clock are reported by the worker. Classic ESP32 is not supported. UART text/input is connected; USB CDC is not integrated. WireUp reads sketch WiFi credentials into the simulated AP and starts a local TAP/NAT bridge automatically before startup, giving guest Ethernet real DHCP, DNS and HTTPS access without fabricated responses; no Bluetooth bridge is provided.' : pico ? 'RP2040 GPIO, UART0, timers and ADC use the real single-core emulator at 125 MHz; USB CDC, second core and wireless are not supported.' : 'Uno/Nano ATmega328P or Mega ATmega2560 GPIO, UART0, timers and ADC use the real AVR emulator at 16 MHz; Nano A6/A7 are analog-only, not digital channels.',
        ...(this.project?.board === 'pi-pico-w' ? ['Pico W compatibility is RP2040 CPU and external GPIO/UART0 only. CYW43 radio, WiFi, Bluetooth and the CYW43-controlled onboard LED are not emulated; firmware that initializes CYW43 may stall. GP25 is not the Pico W onboard LED.'] : []),
        esp ? 'ESP GPIO observations are coarse 150 ms snapshots of output and output-enable registers, not edge-accurate capture. Input readback and pull configuration are unavailable in the pinned WASM API; input levels reflect host button injection only and otherwise remain unknown. Button release drives the opposite rail as a logical approximation. PWM, addressable onboard LEDs and external I2C/SPI sensor models are not integrated. SSD1306 OLED is the exception: firmware that opts into the virtual-display handshake emits its real Adafruit GFX framebuffer over UART, and WireUp paints it with the same SSD1306Core used by the AVR I2C model; the guest SDA/SCL pins are not used by that channel.' : 'Digital edge capture uses simulator timestamps; the bounded shared ring drops oldest edges on overrun. Unobserved levels are unknown.',
        ...SHARED_LIMITATIONS_HEAD,
        ...(pico ? ['The Pico/Pico W adapter is limited to upstream rotary and slide potentiometer ADC input on external GP26–GP28 with the selected board’s 3V3/ground wiring. GP29, servo and HC-SR04 are not enabled. Rotary potentiometer behavior is verified with real Pico/Pico W firmware; slider behavior is verified on Uno only.'] : []),
        ...SHARED_LIMITATIONS_TAIL,
        this.virtualDisplayEnabled
          ? 'SSD1306 OLED on this ESP32-S3 run uses WireUp’s virtual-display channel, not guest I2C: the firmware’s real Adafruit GFX framebuffer is sent over UART and rendered by the same SSD1306Core as the AVR OLED. The UART frame lines are filtered from the serial monitor; SDA/SCL wiring is still shown for hardware reference. I2C LCD1602/LCD2004, MPU6050, DS1307 and DS3231 remain AVR-only.'
          : 'SSD1306 OLED, I2C LCD1602/LCD2004, MPU6050, DS1307 and DS3231 use their original upstream I2C models and scoped bus fabric on Uno A4/A5 only. VCC/VIN accepts Uno 3V3 or 5V; the 8-pin 3V3 pad requires Uno 3V3. Other boards and unwired displays are not enabled.',
        SPI_LIMITATION,
        ...supportWarnings,
      ],
    }
  }

  sendSerial(text: string) {
    if (!this.simulator?.isRunning()) throw new Error('Start the simulation before sending serial input.')
    const uart = this.simulator.getBusBinding().uart?.[0]
    if (!uart) throw new Error('UART input is not available.')
    for (const byte of new TextEncoder().encode(text)) uart.receive(byte)
  }

  /** Firmware joystick marker -> local Android appliance input bridge. */
  private async forwardAndroidInput(direction: string, simulator: Simulator) {
    try {
      const response = await fetch('/api/android-bridge/input', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ direction }),
      })
      if (!response.ok) throw new Error((await response.text()).slice(0, 240))
      this.appendAndroidStatus(`[android] ${direction} sent\n`, simulator)
    } catch (error) {
      this.appendAndroidStatus(`[android] ${direction} failed: ${error instanceof Error ? error.message : String(error)}\n`, simulator)
    }
  }

  private appendAndroidStatus(text: string, simulator: Simulator) {
    if (this.simulator === simulator && !this.disposed) this.serial = (this.serial + text).slice(-65536)
  }

  dispose() {
    this.disposed = true
    this.startupVersion++
    this.simulator?.stop()
    this.releaseAttachments()
    if (this.timer) clearInterval(this.timer)
    this.clearReconnect()
    this.stopHeartbeat()
    if (this.visibilityHandler) document.removeEventListener('visibilitychange', this.visibilityHandler)
    this.visibilityHandler = null
    this.closeSocket()
    this.elements.clear()
    this.listeners.clear()
  }
}
