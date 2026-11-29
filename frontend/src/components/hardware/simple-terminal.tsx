import { useEffect, useRef } from 'react'
import { Terminal } from '@xterm/xterm'
import { FitAddon } from '@xterm/addon-fit'
import '@xterm/xterm/css/xterm.css'
import { apiHeaders, apiUrl } from '../../lib/api-base'
import { opencodeSessionId } from '../../lib/background-terminal'
import { currentTheme } from '../../lib/theme'

export interface SimpleTerminalProps {
  projectId: string
  sessionId: string | null
  active: boolean
}

// xterm paints its own canvas, so it follows the workspace appearance in JS.
const TERMINAL_THEMES = {
  dark: { background: '#000000', foreground: '#d4d4d4', cursor: '#d4d4d4', selectionBackground: '#264f78' },
  light: { background: '#ffffff', foreground: '#1d1d1f', cursor: '#1d1d1f', selectionBackground: '#add6ff' },
}

const FAST_POLL_MS = 140
const IDLE_POLL_MS = 450
const FAST_POLL_WINDOW_MS = 2000

type PollController = {
  setEnabled: (enabled: boolean) => void
  wake: () => void
}

function encodeBase64(text: string): string {
  const bytes = new TextEncoder().encode(text)
  let binary = ''
  for (const byte of bytes) binary += String.fromCharCode(byte)
  return btoa(binary)
}

function decodeBase64(payload: string): Uint8Array {
  const binary = atob(payload)
  const bytes = new Uint8Array(binary.length)
  for (let index = 0; index < binary.length; index++) bytes[index] = binary.charCodeAt(index)
  return bytes
}

export function SimpleTerminal({ projectId, sessionId, active }: SimpleTerminalProps) {
  const hostRef = useRef<HTMLDivElement | null>(null)
  const terminalRef = useRef<Terminal | null>(null)
  const sessionRef = useRef<string | null>(sessionId)
  const activeRef = useRef(active)
  const pollRef = useRef<PollController | null>(null)
  const sendResizeRef = useRef<((rows: number, cols: number) => void) | null>(null)
  const scheduleFitRef = useRef<((after?: () => void) => void) | null>(null)
  const lastResizeRef = useRef<{ session: string | null; rows: number; cols: number }>({ session: null, rows: 0, cols: 0 })

  useEffect(() => {
    const host = hostRef.current
    if (!host) return
    const endpoint = `/api/hardware/project/${encodeURIComponent(projectId)}`
    const post = (path: string, payload?: unknown) => fetch(apiUrl(endpoint + path), {
      method: 'POST',
      headers: apiHeaders({ 'Content-Type': 'application/json' }),
      body: payload === undefined ? undefined : JSON.stringify(payload),
    })

    const terminal = new Terminal({
      cursorBlink: true,
      fontFamily: 'Consolas, "DejaVu Sans Mono", monospace',
      fontSize: 11,
      theme: TERMINAL_THEMES[currentTheme()],
    })
    const themeObserver = new MutationObserver(() => { terminal.options.theme = TERMINAL_THEMES[currentTheme()] })
    themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
    const fit = new FitAddon()
    terminal.loadAddon(fit)
    terminal.open(host)
    terminal.focus()
    terminalRef.current = terminal

    // One resize POST per size/session change. The terminal stays mounted while
    // hidden, and a new session always gets its initial size sent.
    const sendResize = (rows: number, cols: number) => {
      const session = sessionRef.current
      const last = lastResizeRef.current
      if (!session || rows <= 0 || cols <= 0) return
      if (last.session === session && last.rows === rows && last.cols === cols) return
      lastResizeRef.current = { session, rows, cols }
      void post(`/terminal/${encodeURIComponent(session)}/resize`, { rows, cols }).catch(() => {})
    }
    sendResizeRef.current = sendResize

    let fitFrame: number | undefined
    const scheduleFit = (after?: () => void) => {
      if (fitFrame !== undefined) cancelAnimationFrame(fitFrame)
      fitFrame = requestAnimationFrame(() => {
        fitFrame = undefined
        try {
          fit.fit()
          after?.()
        } catch { /* not laid out yet or hidden; keep the last valid size */ }
      })
    }
    scheduleFitRef.current = scheduleFit

    const dataSubscription = terminal.onData(data => {
      const session = sessionRef.current
      if (!session) return
      void post(`/terminal/${encodeURIComponent(session)}/input`, { data: encodeBase64(data) }).catch(() => {})
      // Input usually produces output right away: pull it now instead of
      // waiting out an idle-timer tick.
      pollRef.current?.wake()
    })
    const resizeSubscription = terminal.onResize(() => sendResize(terminal.rows, terminal.cols))
    scheduleFit()
    const observer = new ResizeObserver(() => scheduleFit())
    observer.observe(host)

    return () => {
      if (fitFrame !== undefined) cancelAnimationFrame(fitFrame)
      observer.disconnect()
      themeObserver.disconnect()
      dataSubscription.dispose()
      resizeSubscription.dispose()
      terminal.dispose()
      terminalRef.current = null
      sendResizeRef.current = null
      scheduleFitRef.current = null
    }
  }, [projectId])

  // Polling is suspended while the dock is closed or the page is hidden, but
  // the PTY and its server-side output buffer keep running. A serialized
  // timeout chain guarantees output is appended in order without overlap.
  useEffect(() => {
    sessionRef.current = sessionId
    if (!sessionId) return
    const endpoint = `/api/hardware/project/${encodeURIComponent(projectId)}/terminal/${encodeURIComponent(sessionId)}`
    let disposed = false
    let ended = false
    let enabled = activeRef.current && !document.hidden
    let inFlight = false
    let timer: ReturnType<typeof setTimeout> | undefined
    let lastActivity = Date.now()

    const schedule = (delay: number) => {
      if (timer !== undefined) {
        clearTimeout(timer)
        timer = undefined
      }
      if (disposed || ended || !enabled) return
      timer = setTimeout(() => {
        timer = undefined
        void poll()
      }, delay)
    }

    const poll = async () => {
      if (disposed || ended || !enabled || inFlight) return
      inFlight = true
      try {
        if (timer !== undefined) {
          clearTimeout(timer)
          timer = undefined
        }
        const response = await fetch(apiUrl(`${endpoint}/output`), { headers: apiHeaders() })
        if (disposed || ended) return
        if (response.status === 404) {
          ended = true
          terminalRef.current?.write('\r\n[terminal session ended]\r\n')
          return
        }
        if (!response.ok) return
        const data = await response.json() as { data?: string }
        if (!disposed && !ended && data.data) {
          terminalRef.current?.write(decodeBase64(data.data))
          lastActivity = Date.now()
        }
      } catch { /* the next chained tick retries */ } finally {
        inFlight = false
        schedule(Date.now() - lastActivity < FAST_POLL_WINDOW_MS ? FAST_POLL_MS : IDLE_POLL_MS)
      }
    }

    const controller: PollController = {
      setEnabled(next: boolean) {
        if (disposed || next === enabled) return
        enabled = next
        if (enabled) {
          // Catch up immediately from the server-side buffer on re-activation.
          lastActivity = Date.now()
          void poll()
        } else if (timer !== undefined) {
          clearTimeout(timer)
          timer = undefined
        }
      },
      wake() {
        if (disposed || ended || !enabled) return
        lastActivity = Date.now()
        if (inFlight) return // completion schedules the next fast tick
        if (timer !== undefined) {
          clearTimeout(timer)
          timer = undefined
        }
        void poll()
      },
    }
    pollRef.current = controller
    void poll()
    return () => {
      disposed = true
      if (timer !== undefined) clearTimeout(timer)
      if (pollRef.current === controller) pollRef.current = null
    }
  }, [projectId, sessionId])

  useEffect(() => {
    activeRef.current = active
    const update = () => pollRef.current?.setEnabled(activeRef.current && !document.hidden)
    update()
    document.addEventListener('visibilitychange', update)
    return () => document.removeEventListener('visibilitychange', update)
  }, [active])

  useEffect(() => {
    if (!active) return
    scheduleFitRef.current?.(() => {
      const terminal = terminalRef.current
      if (terminal) sendResizeRef.current?.(terminal.rows, terminal.cols)
    })
  }, [active, projectId, sessionId])

  return (
    <div className="hw-terminal-shell" data-active={active}>
      <div className="hw-terminal-head" title="This terminal, chat session and files are bound to this project.">
        <span>Project <code>{projectId || '…'}</code></span>
        <code>{opencodeSessionId(projectId || '')}</code>
      </div>
      <div ref={hostRef} className="hw-dock-body hw-simple-terminal" data-active={active} aria-label="Terminal" />
    </div>
  )
}
