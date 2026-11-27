import { useEffect, useRef } from 'react'
import { Terminal } from '@xterm/xterm'
import { FitAddon } from '@xterm/addon-fit'
import '@xterm/xterm/css/xterm.css'
import { apiHeaders, apiUrl } from '../../lib/api-base'

export interface SimpleTerminalProps {
  projectId: string
  sessionId: string | null
  active: boolean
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
  const fitRef = useRef<FitAddon | null>(null)
  const sessionRef = useRef<string | null>(sessionId)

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
      theme: { background: '#000000', foreground: '#d4d4d4', cursor: '#d4d4d4', selectionBackground: '#264f78' },
    })
    const fit = new FitAddon()
    terminal.loadAddon(fit)
    terminal.open(host)
    terminal.focus()
    terminalRef.current = terminal
    fitRef.current = fit

    const dataSubscription = terminal.onData(data => {
      const session = sessionRef.current
      if (session) void post(`/terminal/${encodeURIComponent(session)}/input`, { data: encodeBase64(data) }).catch(() => {})
    })
    const resizeSubscription = terminal.onResize(() => {
      const session = sessionRef.current
      if (session) void post(`/terminal/${encodeURIComponent(session)}/resize`, { rows: terminal.rows, cols: terminal.cols }).catch(() => {})
    })
    const frame = requestAnimationFrame(() => { try { fit.fit() } catch { /* not laid out yet */ } })
    const observer = new ResizeObserver(() => { try { fit.fit() } catch { /* hidden */ } })
    observer.observe(host)

    return () => {
      cancelAnimationFrame(frame)
      observer.disconnect()
      dataSubscription.dispose()
      resizeSubscription.dispose()
      terminal.dispose()
      terminalRef.current = null
      fitRef.current = null
    }
  }, [projectId])

  useEffect(() => {
    sessionRef.current = sessionId
    if (!sessionId) return
    const endpoint = `/api/hardware/project/${encodeURIComponent(projectId)}/terminal/${encodeURIComponent(sessionId)}`
    let stopped = false
    let timer: ReturnType<typeof setInterval> | undefined
    const poll = async () => {
      if (stopped) return
      try {
        const response = await fetch(apiUrl(`${endpoint}/output`), { headers: apiHeaders() })
        if (stopped) return
        if (response.status === 404) {
          stopped = true
          if (timer) clearInterval(timer)
          terminalRef.current?.write('\r\n[terminal session ended]\r\n')
          return
        }
        if (!response.ok) return
        const data = await response.json() as { data?: string }
        if (data.data && !stopped) terminalRef.current?.write(decodeBase64(data.data))
      } catch { /* polling resumes on the next tick */ }
    }
    timer = setInterval(() => { void poll() }, 120)
    void poll()
    return () => { stopped = true; if (timer) clearInterval(timer) }
  }, [projectId, sessionId])

  useEffect(() => {
    if (!active) return
    const frame = requestAnimationFrame(() => {
      try { fitRef.current?.fit() } catch { /* not laid out yet */ }
      const session = sessionRef.current
      if (!session) return
      const terminal = terminalRef.current
      if (!terminal) return
      void fetch(apiUrl(`/api/hardware/project/${encodeURIComponent(projectId)}/terminal/${encodeURIComponent(session)}/resize`), {
        method: 'POST',
        headers: apiHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ rows: terminal.rows, cols: terminal.cols }),
      }).catch(() => {})
    })
    return () => cancelAnimationFrame(frame)
  }, [active, projectId, sessionId])

  return <div ref={hostRef} className="hw-dock-body hw-simple-terminal" data-active={active} aria-label="Terminal" />
}
