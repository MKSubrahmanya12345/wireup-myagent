import type { HardwareArtifact, HardwareProject } from '../lib/hardware'

// Bundle the upstream module without imposing its older declarations on the
// application type check (the same seam velxioParts.ts uses).
type SSD1306CoreType = new () => {
  buffer: Uint8Array
  loadFramebuffer(bytes: Uint8Array): void
  syncElement(element: HTMLElement): void
}
type ProtocolModule = { SSD1306Core: SSD1306CoreType }
const protocolModules = import.meta.glob<ProtocolModule>('../../../vendor/velxio/frontend/src/simulation/parts/ProtocolParts.ts', { eager: true })
const SSD1306Core = protocolModules['../../../vendor/velxio/frontend/src/simulation/parts/ProtocolParts.ts'].SSD1306Core

/**
 * WireUp's ESP virtual-display transport.
 *
 * The pinned esp-emulator WASM exposes GPIO/UART/Wi-Fi but no I2C or SPI
 * peripheral API, so a guest SSD1306 transport cannot be sampled from the
 * host. Instead, firmware that opts in emits the real Adafruit GFX
 * framebuffer as one bounded, printable UART line. The host paints those
 * bytes with the same SSD1306Core the AVR I2C model uses.
 *
 * This is guest rendering, not a fabricated image: every pixel comes out of
 * the firmware's own display buffer. The control channel is deliberately a
 * frame marker on UART, filtered out of the visible serial monitor.
 */
export const ESP_FRAME_PREFIX = 'WUFRAME:'
export const ESP_FRAME_BYTES = 128 * 8
const ESP_FRAME_HEX_LENGTH = ESP_FRAME_BYTES * 2
const SSD1306_TYPES = new Set(['ssd1306', 'ssd1306-i2c-4pin'])

type Panel = { element: HTMLElement; core: InstanceType<SSD1306CoreType> }

export function isEspVirtualDisplayType(type: string): boolean {
  return SSD1306_TYPES.has(type)
}

export function hasEspVirtualDisplayOled(project: HardwareProject): boolean {
  return project.components.some(component => isEspVirtualDisplayType(component.type))
}

export function firmwareUsesEspVirtualDisplay(artifact?: HardwareArtifact | { source?: string } | null): boolean {
  const source = (artifact as { source?: unknown } | null | undefined)?.source
  return typeof source === 'string' && source.includes(ESP_FRAME_PREFIX)
}

/**
 * Line-oriented parser for the frame channel. Normal serial characters are
 * forwarded immediately; only a line that starts with the frame prefix is
 * buffered and hidden from the serial monitor.
 */
export class EspFrameParser {
  private mode: 'normal' | 'candidate' | 'frame' = 'normal'
  private pending = ''
  private atLineStart = true

  constructor(
    private readonly onFrame: (bytes: Uint8Array) => void,
    private readonly onText: (text: string) => void,
  ) {}

  consume(text: string): void {
    for (const char of text) {
      if (char === '\n') {
        if (this.mode === 'frame') this.finishFrame(this.pending)
        else if (this.mode === 'candidate') this.onText(`${this.pending}\n`)
        else this.onText('\n')
        this.reset()
        continue
      }
      if (this.mode === 'frame') {
        this.pending += char
        continue
      }
      if (this.mode === 'candidate') {
        this.pending += char
        if (ESP_FRAME_PREFIX.startsWith(this.pending)) {
          if (this.pending === ESP_FRAME_PREFIX) this.mode = 'frame'
          continue
        }
        this.onText(this.pending)
        this.pending = ''
        this.mode = 'normal'
        continue
      }
      if (this.atLineStart) {
        this.atLineStart = false
        if (ESP_FRAME_PREFIX.startsWith(char)) {
          this.pending = char
          this.mode = 'candidate'
        } else this.onText(char)
      } else this.onText(char)
    }
  }

  private finishFrame(line: string): void {
    const hex = line.slice(ESP_FRAME_PREFIX.length).trim()
    if (hex.length === ESP_FRAME_HEX_LENGTH && /^[0-9a-f]+$/i.test(hex)) {
      const bytes = new Uint8Array(ESP_FRAME_BYTES)
      for (let i = 0; i < bytes.length; i++) bytes[i] = Number.parseInt(hex.slice(i * 2, i * 2 + 2), 16)
      this.onFrame(bytes)
      return
    }
    // Never silently swallow a malformed line that looked like a frame.
    this.onText(`${line}\n`)
  }

  private reset(): void {
    this.mode = 'normal'
    this.pending = ''
    this.atLineStart = true
  }
}

/** One SSD1306 panel per component, all sharing the last frame received. */
export class EspVirtualDisplay {
  private panels = new Map<string, Panel>()
  private latest: Uint8Array | null = null

  attach(id: string, element: HTMLElement): void {
    let panel = this.panels.get(id)
    if (!panel) {
      panel = { element, core: new SSD1306Core() }
      this.panels.set(id, panel)
    } else panel.element = element
    if (this.latest) {
      panel.core.loadFramebuffer(this.latest)
      panel.core.syncElement(element)
    }
  }

  release(id: string): void {
    this.panels.delete(id)
  }

  clear(): void {
    this.panels.clear()
    this.latest = null
  }

  get attached(): boolean { return this.panels.size > 0 }

  renderFrame(bytes: Uint8Array): void {
    if (bytes.length !== ESP_FRAME_BYTES) return
    this.latest = bytes.slice()
    for (const panel of this.panels.values()) {
      panel.core.loadFramebuffer(bytes)
      panel.core.syncElement(panel.element)
    }
  }
}
