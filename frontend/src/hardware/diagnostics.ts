// Browser-side runtime diagnostics.
//
// Everything that went wrong with the simulator so far only existed in the user's own
// DevTools console, so a deployed failure was invisible from the server side. This is a
// bounded, timestamped event log that the runtime reports to the backend (see
// hardwareApi.diagnostics), where it lands in the Render log next to the server's own
// view of the same run. It also exposes window.__wireupDiagnostics() for a live copy.

export type DiagnosticLevel = 'info' | 'warn' | 'error'

export type DiagnosticEvent = {
  /** Milliseconds since the recorder was created, so events can be ordered reliably. */
  at: number
  level: DiagnosticLevel
  /** Short machine-readable name, e.g. 'socket-close', 'run-failed', 'halt'. */
  code: string
  detail?: string
}

export type DiagnosticSnapshot = {
  /** Coarse runtime state at the time of the snapshot. */
  summary: Record<string, string | number | boolean | null>
  events: DiagnosticEvent[]
}

const MAX_EVENTS = 80
// A single line must stay readable in a log viewer.
const MAX_DETAIL = 400

export class RuntimeDiagnostics {
  private readonly startedAt = Date.now()
  private events: DiagnosticEvent[] = []
  private listeners = new Set<(event: DiagnosticEvent) => void>()

  record(level: DiagnosticLevel, code: string, detail?: unknown) {
    const event: DiagnosticEvent = {
      at: Date.now() - this.startedAt,
      level,
      code,
      ...(detail === undefined ? {} : { detail: format(detail) }),
    }
    this.events.push(event)
    if (this.events.length > MAX_EVENTS) this.events.splice(0, this.events.length - MAX_EVENTS)
    for (const listener of this.listeners) {
      try { listener(event) } catch { /* A broken listener must not break the runtime. */ }
    }
    return event
  }

  info(code: string, detail?: unknown) { return this.record('info', code, detail) }
  warn(code: string, detail?: unknown) { return this.record('warn', code, detail) }
  error(code: string, detail?: unknown) { return this.record('error', code, detail) }

  subscribe(listener: (event: DiagnosticEvent) => void) {
    this.listeners.add(listener)
    return () => { this.listeners.delete(listener) }
  }

  /** Warnings and errors only: what is worth putting in a server log. */
  problems(limit = 20): DiagnosticEvent[] {
    return this.events.filter(event => event.level !== 'info').slice(-limit)
  }

  recent(limit = 20): DiagnosticEvent[] {
    return this.events.slice(-limit)
  }

  snapshot(summary: DiagnosticSnapshot['summary'] = {}): DiagnosticSnapshot {
    return { summary, events: this.recent(40) }
  }

  clear() { this.events = [] }
}

function format(detail: unknown): string {
  let text: string
  if (detail instanceof Error) text = `${detail.name}: ${detail.message}`
  else if (typeof detail === 'string') text = detail
  else {
    try { text = JSON.stringify(detail) } catch { text = String(detail) }
  }
  return text.length > MAX_DETAIL ? `${text.slice(0, MAX_DETAIL)}…` : text
}

/**
 * Install a read-only debugging hook once, so anyone (or an agent) can copy the runtime's
 * own account of a session from the browser console without redeploying:
 *
 *   __wireupDiagnostics()
 */
export function installDiagnosticsHook(getSnapshot: () => DiagnosticSnapshot): void {
  if (typeof window === 'undefined') return
  const target = window as unknown as { __wireupDiagnostics?: () => DiagnosticSnapshot }
  if (target.__wireupDiagnostics) return
  target.__wireupDiagnostics = getSnapshot
}
