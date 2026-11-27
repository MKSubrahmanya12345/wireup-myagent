// Browser-side input for the Android appliance session. Kept local to the
// Studio so the appliance token never reaches the browser: these messages go
// over the proxied WebRTC signaling socket, which only carries input events.

export type Rect = { left: number; top: number; width: number; height: number }
export type Frame = { width: number; height: number }
export type AndroidMessage = Record<string, unknown>

const LINE_PX = 40
const MAX_CONTACTS = 10
const MAX_TEXT = 60000

const round1 = (value: number) => Math.round(value * 10) / 10
const clamp = (value: number, low: number, high: number) => Math.max(low, Math.min(high, value))

export function contentRect(rect: Rect, frame: Frame): Rect {
  const scale = Math.min(rect.width / Math.max(frame.width, 1), rect.height / Math.max(frame.height, 1))
  const width = frame.width * scale
  const height = frame.height * scale
  return {
    left: rect.left + (rect.width - width) / 2,
    top: rect.top + (rect.height - height) / 2,
    width,
    height,
  }
}

export function frameTurns(frame: Frame, device: Frame): number {
  return frame.width >= frame.height === device.width >= device.height ? 0 : 3
}

const UNTURN: Array<(u: number, v: number) => [number, number]> = [
  (u, v) => [u, v],
  (u, v) => [v, 1 - u],
  (u, v) => [1 - u, 1 - v],
  (u, v) => [1 - v, u],
]

export function mapPoint(clientX: number, clientY: number, rect: Rect, frame: Frame, device: Frame) {
  const area = contentRect(rect, frame)
  const u = (clientX - area.left) / Math.max(area.width, 1)
  const v = (clientY - area.top) / Math.max(area.height, 1)
  const inside = u >= 0 && u <= 1 && v >= 0 && v <= 1
  const [fx, fy] = UNTURN[frameTurns(frame, device)](clamp(u, 0, 1), clamp(v, 0, 1))
  return {
    x: clamp(Math.floor(fx * device.width), 0, device.width - 1),
    y: clamp(Math.floor(fy * device.height), 0, device.height - 1),
    inside,
  }
}

export function touchPressure(pressure: number): number {
  return pressure > 0 ? Math.min(1, pressure) : 1
}

type Contact = { id: number; x: number; y: number; pressure: number }

export class TouchTable {
  private contacts = new Map<number, Contact>()

  has(pointerId: number) { return this.contacts.has(pointerId) }
  get size() { return this.contacts.size }

  private freeId(): number | null {
    const used = new Set([...this.contacts.values()].map(contact => contact.id))
    for (let id = 1; id <= MAX_CONTACTS; id++) if (!used.has(id)) return id
    return null
  }

  private message(lifted?: Contact): AndroidMessage {
    const touches = [...this.contacts.values()].map(({ id, x, y, pressure }) => ({ id, x, y, pressure }))
    if (lifted) touches.push({ id: lifted.id, x: lifted.x, y: lifted.y, pressure: 0 })
    return { type: 'touch', touches }
  }

  down(pointerId: number, x: number, y: number, pressure: number): AndroidMessage | null {
    const id = this.freeId()
    if (id === null) return null
    this.contacts.set(pointerId, { id, x, y, pressure })
    return this.message()
  }

  move(pointerId: number, x: number, y: number, pressure: number): boolean {
    const contact = this.contacts.get(pointerId)
    if (!contact || (contact.x === x && contact.y === y && contact.pressure === pressure)) return false
    Object.assign(contact, { x, y, pressure })
    return true
  }

  snapshot(): AndroidMessage | null {
    return this.contacts.size ? this.message() : null
  }

  up(pointerId: number, x?: number, y?: number): AndroidMessage | null {
    const contact = this.contacts.get(pointerId)
    if (!contact) return null
    this.contacts.delete(pointerId)
    return this.message({ ...contact, x: x ?? contact.x, y: y ?? contact.y })
  }

  releaseAll(): AndroidMessage | null {
    if (!this.contacts.size) return null
    const touches = [...this.contacts.values()].map(({ id, x, y }) => ({ id, x, y, pressure: 0 }))
    this.contacts.clear()
    return { type: 'touch', touches }
  }
}

export function chunkText(text: string, size = MAX_TEXT): string[] {
  const chunks: string[] = []
  for (let start = 0; start < text.length;) {
    let end = Math.min(text.length, start + size)
    const last = text.charCodeAt(end - 1)
    if (end < text.length && last >= 0xd800 && last <= 0xdbff) end--
    chunks.push(text.slice(start, end))
    start = end
  }
  return chunks
}

const IGNORED = new Set(['CapsLock', 'Dead', 'Process', 'Unidentified'])
const keyMessage = (key: string, code: string, action: string): AndroidMessage => ({ type: 'key', key, code, action })

function classifyKey(event: KeyboardEvent): { kind: string; key?: string; text?: string } {
  if (event.isComposing || event.keyCode === 229 || IGNORED.has(event.key)) return { kind: 'ignore' }
  if ((event.ctrlKey || event.metaKey) && !event.altKey && event.key.toLowerCase() === 'v') return { kind: 'paste' }
  const chars = [...event.key]
  if (chars.length !== 1) return { kind: 'named', key: event.key }
  if (event.key >= ' ' && event.key <= '~') return { kind: 'press', key: event.key }
  if (event.metaKey || (event.ctrlKey && !event.altKey)) return { kind: 'ignore' }
  return { kind: 'text', text: event.key }
}

export class KeyTracker {
  private held = new Map<string, { key: string; code: string }>()

  keydown(event: KeyboardEvent): { handled: boolean; messages: AndroidMessage[] } {
    const result = classifyKey(event)
    const code = event.code || event.key
    switch (result.kind) {
      case 'press':
        return { handled: true, messages: [keyMessage(result.key!, code, 'press')] }
      case 'text':
        return { handled: true, messages: [{ type: 'text', text: result.text }] }
      case 'named':
        if (event.repeat) return { handled: true, messages: [] }
        this.held.set(code, { key: result.key!, code })
        return { handled: true, messages: [keyMessage(result.key!, code, 'down')] }
      default:
        return { handled: false, messages: [] }
    }
  }

  keyup(event: KeyboardEvent): { handled: boolean; messages: AndroidMessage[] } {
    const code = event.code || event.key
    const held = this.held.get(code)
    if (held) {
      this.held.delete(code)
      return { handled: true, messages: [keyMessage(held.key, held.code, 'up')] }
    }
    return { handled: classifyKey(event).kind === 'press', messages: [] }
  }

  releaseAll(): AndroidMessage[] {
    const messages = [...this.held.values()].map(({ key, code }) => keyMessage(key, code, 'up'))
    this.held.clear()
    return messages
  }
}

type InputOptions = {
  screen: HTMLElement
  sink: HTMLTextAreaElement
  geometry: () => { rect: Rect; frame: Frame; device: Frame }
  send: (message: AndroidMessage) => boolean
  enabled: () => boolean
  onInput?: () => void
  capture?: boolean
  onCapture?: (on: boolean) => void
}

/** Pointer, wheel and keyboard input on the Android video surface. */
export class DisplayInput {
  private options: InputOptions
  private controller = new AbortController()
  private touches = new TouchTable()
  private keys = new KeyTracker()
  private mouse: { pointerId: number; x: number; y: number; buttons: number; dirty: boolean } | null = null
  private wheel: { x: number; y: number; dx: number; dy: number } | null = null
  private touchesMoved = false
  private frame = 0
  capture: boolean

  constructor(options: InputOptions) {
    this.options = options
    this.capture = Boolean(options.capture)
    const { screen, sink } = options
    const signal = this.controller.signal
    screen.addEventListener('pointerdown', e => this.down(e), { signal })
    screen.addEventListener('pointermove', e => this.move(e), { signal })
    screen.addEventListener('pointerup', e => this.up(e, false), { signal })
    screen.addEventListener('pointercancel', e => this.up(e, true), { signal })
    screen.addEventListener('lostpointercapture', e => this.up(e, true), { signal })
    screen.addEventListener('wheel', e => this.onWheel(e), { passive: false, signal })
    screen.addEventListener('contextmenu', e => e.preventDefault(), { signal })
    screen.addEventListener('dragstart', e => e.preventDefault(), { signal })
    sink.addEventListener('keydown', e => this.onKeydown(e), { signal })
    sink.addEventListener('keyup', e => this.onKeyup(e), { signal })
    sink.addEventListener('beforeinput', e => this.onBeforeInput(e), { signal })
    sink.addEventListener('compositionend', e => this.text((e as CompositionEvent).data || ''), { signal })
    sink.addEventListener('paste', e => this.paste(e), { signal })
    sink.addEventListener('input', e => { if (!(e as InputEvent).isComposing) sink.value = '' }, { signal })
  }

  private send(message: AndroidMessage | null) {
    if (message && this.options.enabled() && this.options.send(message)) this.options.onInput?.()
  }

  private point(event: PointerEvent | WheelEvent) {
    const { rect, frame, device } = this.options.geometry()
    return mapPoint(event.clientX, event.clientY, rect, frame, device)
  }

  private down(e: PointerEvent) {
    if (!this.options.enabled()) return
    const point = this.point(e)
    if (!point.inside) return
    e.preventDefault()
    this.focus()
    const screen = this.options.screen
    if (e.pointerType === 'mouse') {
      if (this.mouse) return
      screen.setPointerCapture(e.pointerId)
      this.mouse = { pointerId: e.pointerId, x: point.x, y: point.y, buttons: e.buttons, dirty: false }
      this.send({ type: 'mouse', x: point.x, y: point.y, buttons: e.buttons })
    } else {
      this.flush()
      const message = this.touches.down(e.pointerId, point.x, point.y, touchPressure(e.pressure))
      if (!message) return
      screen.setPointerCapture(e.pointerId)
      this.send(message)
    }
  }

  private move(e: PointerEvent) {
    const mouse = this.mouse
    if (mouse?.pointerId === e.pointerId) {
      const { x, y } = this.point(e)
      Object.assign(mouse, { x, y })
      if (e.buttons !== mouse.buttons) {
        this.flush()
        mouse.buttons = e.buttons
        this.send({ type: 'mouse', x, y, buttons: e.buttons })
        if (!e.buttons) this.mouse = null
      } else {
        mouse.dirty = true
        this.schedule()
      }
    } else if (this.touches.has(e.pointerId)) {
      const { x, y } = this.point(e)
      if (this.touches.move(e.pointerId, x, y, touchPressure(e.pressure))) {
        this.touchesMoved = true
        this.schedule()
      }
    }
  }

  private up(e: PointerEvent, cancelled: boolean) {
    const mouse = this.mouse
    if (mouse?.pointerId === e.pointerId) {
      this.flush()
      const { x, y } = cancelled ? mouse : this.point(e)
      const buttons = cancelled ? 0 : e.buttons
      this.send({ type: 'mouse', x, y, buttons })
      if (!buttons) this.mouse = null
      else Object.assign(mouse, { x, y, buttons })
    } else if (this.touches.has(e.pointerId)) {
      this.flush()
      const { x, y } = cancelled ? { x: undefined, y: undefined } : this.point(e)
      this.send(this.touches.up(e.pointerId, x, y))
    }
  }

  private onWheel(e: WheelEvent) {
    if (e.ctrlKey || !this.options.enabled()) return
    e.preventDefault()
    const { x, y } = this.point(e)
    const pixels = e.deltaMode === 1 ? LINE_PX : e.deltaMode === 2 ? this.options.screen.clientHeight : 1
    const wheel = (this.wheel ??= { x, y, dx: 0, dy: 0 })
    Object.assign(wheel, { x, y })
    wheel.dx += e.deltaX * pixels
    wheel.dy += e.deltaY * pixels
    this.schedule()
  }

  private schedule() {
    if (this.frame) return
    this.frame = requestAnimationFrame(() => {
      this.frame = 0
      this.flush()
    })
  }

  private flush() {
    if (this.frame) {
      cancelAnimationFrame(this.frame)
      this.frame = 0
    }
    if (this.touchesMoved) {
      this.touchesMoved = false
      this.send(this.touches.snapshot())
    }
    if (this.mouse?.dirty) {
      this.mouse.dirty = false
      this.send({ type: 'mouse', x: this.mouse.x, y: this.mouse.y, buttons: this.mouse.buttons })
    }
    if (this.wheel) {
      const wheel = this.wheel
      this.wheel = null
      this.send({ type: 'wheel', x: wheel.x, y: wheel.y, dx: round1(wheel.dx), dy: round1(wheel.dy) })
    }
  }

  focus(soft = false) {
    const { sink } = this.options
    if (!this.capture || (!soft && document.activeElement === sink)) return
    if (soft && document.activeElement === sink) sink.blur()
    sink.inputMode = soft ? 'text' : 'none'
    sink.focus({ preventScroll: true })
  }

  setCapture(on: boolean) {
    this.capture = on
    if (on) this.focus(true)
    else this.options.sink.blur()
    this.options.onCapture?.(on)
  }

  private onKeydown(e: KeyboardEvent) {
    if (!this.capture || !this.options.enabled()) return
    if (e.ctrlKey && e.altKey && e.code === 'KeyK') {
      e.preventDefault()
      this.setCapture(false)
      return
    }
    const { handled, messages } = this.keys.keydown(e)
    if (handled) e.preventDefault()
    messages.forEach(message => this.send(message))
  }

  private onKeyup(e: KeyboardEvent) {
    if (!this.capture || !this.options.enabled()) return
    const { handled, messages } = this.keys.keyup(e)
    if (handled) e.preventDefault()
    messages.forEach(message => this.send(message))
  }

  private onBeforeInput(e: Event) {
    if (!this.capture) return
    const event = e as InputEvent
    if (event.isComposing) return
    let message: AndroidMessage | null = null
    if (event.inputType === 'insertText' || event.inputType === 'insertReplacementText') {
      if (event.data) message = { type: 'text', text: event.data }
    } else if (event.inputType === 'insertLineBreak' || event.inputType === 'insertParagraph') {
      message = keyMessage('Enter', 'Enter', 'press')
    } else if (event.inputType === 'deleteContentBackward') {
      message = keyMessage('Backspace', 'Backspace', 'press')
    } else if (event.inputType === 'deleteContentForward') {
      message = keyMessage('Delete', 'Delete', 'press')
    }
    if (message) {
      e.preventDefault()
      this.send(message)
    }
  }

  private text(text: string) {
    if (text) chunkText(text).forEach(chunk => this.send({ type: 'text', text: chunk }))
    this.options.sink.value = ''
  }

  private paste(e: Event) {
    e.preventDefault()
    this.text((e as ClipboardEvent).clipboardData?.getData('text/plain') || '')
  }

  releaseAll() {
    if (this.frame) cancelAnimationFrame(this.frame)
    this.frame = 0
    this.wheel = null
    this.touchesMoved = false
    this.send(this.touches.releaseAll())
    if (this.mouse) {
      const { x, y } = this.mouse
      this.mouse = null
      this.send({ type: 'mouse', x, y, buttons: 0 })
    }
    this.keys.releaseAll().forEach(message => this.send(message))
  }

  destroy() {
    this.releaseAll()
    this.controller.abort()
  }
}

/** Hardware buttons: down/up pairs so a long Power press opens the power menu. */
export function attachButtons(root: HTMLElement, options: {
  send: (message: AndroidMessage) => boolean
  enabled: () => boolean
  onInput?: () => void
}) {
  const controller = new AbortController()
  const signal = controller.signal
  const held = new Map<number, string>()
  const emit = (name: string, action: string) => {
    if (options.enabled() && options.send({ type: 'button', name, action })) options.onInput?.()
  }
  const release = (pointerId: number) => {
    const name = held.get(pointerId)
    if (name === undefined) return
    held.delete(pointerId)
    emit(name, 'up')
  }
  root.addEventListener('pointerdown', e => {
    const button = (e.target as HTMLElement).closest<HTMLElement>('[data-button]')
    if (!button || button.hasAttribute('disabled') || e.button !== 0) return
    button.setPointerCapture(e.pointerId)
    held.set(e.pointerId, button.dataset.button!)
    emit(button.dataset.button!, 'down')
  }, { signal })
  root.addEventListener('pointerup', e => release(e.pointerId), { signal })
  root.addEventListener('pointercancel', e => release(e.pointerId), { signal })
  root.addEventListener('click', e => {
    const button = (e.target as HTMLElement).closest<HTMLElement>('[data-button]')
    if (button && e.detail === 0) emit(button.dataset.button!, 'press')
  }, { signal })
  root.addEventListener('contextmenu', e => e.preventDefault(), { signal })
  return {
    releaseAll() { [...held.keys()].forEach(release) },
    destroy() { controller.abort() },
  }
}
