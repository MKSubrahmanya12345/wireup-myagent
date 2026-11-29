import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'

type ToolPhase = 'running' | 'done' | 'failed' | 'stopped'

type Line = {
  id: number
  role: 'user' | 'agent' | 'note' | 'tool'
  text: string
  label?: string
  phase?: ToolPhase
}

type AgentDockProps = {
  projectId: string | null
  active: boolean
}

const AGENT_BASE_URL = (import.meta.env.VITE_AGENT_BASE_URL ?? 'http://127.0.0.1:4097')
  .trim().replace(/\/+$/, '')

const TOOL_LABELS: Record<string, string> = {
  wireup_status: 'Checking status',
  wireup_list_projects: 'Listing projects',
  wireup_select_project: 'Selecting project',
  wireup_create_project: 'Creating project',
  wireup_read_project: 'Reading project',
  wireup_search_components: 'Searching components',
  wireup_get_example_reference: 'Reading reference design',
  wireup_search_example_requirements: 'Searching reference designs',
  wireup_add_component: 'Adding component',
  wireup_modify_component: 'Updating component',
  wireup_remove_component: 'Removing component',
  wireup_set_board: 'Setting board',
  wireup_connect_wire: 'Connecting wire',
  wireup_wire_circuit: 'Wiring circuit',
  wireup_remove_wire: 'Removing wire',
  wireup_validate_circuit: 'Validating circuit',
  wireup_analyze_preflight: 'Checking power and pins',
  wireup_analyze_software_contract: 'Checking software contract',
  wireup_generate_bom: 'Generating parts list',
  wireup_calculator: 'Calculating values',
  wireup_generate_firmware: 'Generating firmware',
  wireup_read_firmware: 'Reading firmware',
  wireup_edit_firmware: 'Editing firmware',
  wireup_compile_firmware: 'Compiling firmware',
  wireup_read_compiler_errors: 'Reading compiler errors',
  wireup_install_library: 'Installing library',
  wireup_uninstall_library: 'Removing library',
  wireup_set_project_libraries: 'Setting libraries',
  wireup_list_libraries: 'Listing libraries',
  wireup_search_libraries: 'Searching libraries',
  wireup_run_simulation: 'Running simulation',
  wireup_stop_simulation: 'Stopping simulation',
  wireup_read_simulation_results: 'Reading simulation results',
  wireup_read_instruments: 'Reading instruments',
  wireup_probe_pin: 'Measuring pin',
  wireup_set_component_input: 'Setting component input',
  wireup_run_testbench: 'Running testbench',
  wireup_verify_behavior: 'Verifying behavior',
  wireup_verify_fullstack: 'Checking full stack',
  wireup_send_serial: 'Sending serial data',
  wireup_read_serial: 'Reading serial data',
  wireup_write_software_file: 'Writing software file',
  wireup_edit_software_file: 'Editing software file',
  wireup_delete_software_file: 'Deleting software file',
  wireup_read_software_file: 'Reading software file',
  wireup_list_software_files: 'Listing software files',
  wireup_run_software_command: 'Running software command',
  wireup_manage_software_server: 'Managing software server',
  wireup_request_software_endpoint: 'Checking endpoint',
  wireup_read_software_diagnostics: 'Reading browser errors',
  wireup_publish_hosted_app: 'Publishing app',
  read: 'Reading file',
  write: 'Writing file',
  edit: 'Editing file',
  patch: 'Patching file',
  glob: 'Finding files',
  grep: 'Searching files',
  list_directory: 'Listing files',
  shell: 'Running command',
  webfetch: 'Fetching page',
  websearch: 'Searching web',
  execute: 'Running tool script',
  subagent: 'Starting subagent',
  skill: 'Loading skill',
  todo: 'Updating tasks',
  todo_write: 'Updating tasks',
}

const PHASE_TEXT: Record<ToolPhase, string> = {
  running: 'running',
  done: 'done',
  failed: 'failed',
  stopped: 'stopped',
}

/** Defensive cleanup for providers that stream raw content blocks as text. */
function cleanToken(raw: string): string {
  if (!raw.includes('"type"')) return raw
  const found: string[] = []
  const pattern = /"text"\s*:\s*"((?:\\.|[^"\\])*)"/g
  let match: RegExpExecArray | null
  while ((match = pattern.exec(raw)) !== null) {
    try { found.push(JSON.parse(`"${match[1]}"`)) } catch { found.push(match[1]) }
  }
  return found.join('')
}

function toolLabel(raw: string): string {
  const name = raw.trim()
  if (TOOL_LABELS[name]) return TOOL_LABELS[name]
  const base = name.replace(/^wireup_/, '').replace(/[_-]+/g, ' ').replace(/\s+/g, ' ').trim()
  return base ? base.charAt(0).toUpperCase() + base.slice(1) : 'Tool'
}

/** Chat panel for the local LangGraph agent, bound to the current project. */
export function AgentDock({ projectId, active }: AgentDockProps) {
  const [lines, setLines] = useState<Line[]>([])
  const [input, setInput] = useState('')
  const [busy, setBusy] = useState(false)
  const [status, setStatus] = useState('')
  const sequence = useRef(0)
  const gotText = useRef(false)
  const stopped = useRef(false)
  const agentLineId = useRef<number | null>(null)
  const pending = useRef<Record<string, number[]>>({})
  const controller = useRef<AbortController | null>(null)
  const scrollRef = useRef<HTMLDivElement | null>(null)

  const sessionId = `wireup-${projectId ?? 'global'}`

  useEffect(() => {
    setLines([])
    setStatus('')
    agentLineId.current = null
    pending.current = {}
  }, [sessionId])

  useEffect(() => () => controller.current?.abort(), [])

  useEffect(() => {
    scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight })
  }, [lines, active])

  function append(role: Line['role'], text: string) {
    sequence.current += 1
    setLines(current => [...current, { id: sequence.current, role, text }])
  }

  function appendTool(name: string) {
    const label = toolLabel(name)
    const id = ++sequence.current
    setLines(current => [...current, {
      id,
      role: 'tool',
      label,
      text: `${label} — ${PHASE_TEXT.running}`,
      phase: 'running',
    }])
    const queue = pending.current[name] ?? []
    queue.push(id)
    pending.current[name] = queue
  }

  function updateTool(name: string, phase: ToolPhase) {
    const queue = pending.current[name]
    const id = queue?.shift()
    if (id === undefined) return
    if (queue && queue.length === 0) delete pending.current[name]
    setLines(current => current.map(line => line.id === id && line.role === 'tool'
      ? { ...line, phase, text: `${line.label ?? toolLabel(name)} — ${PHASE_TEXT[phase]}` }
      : line))
  }

  function finishPending(phase: ToolPhase) {
    pending.current = {}
    setLines(current => current.map(line => line.role === 'tool' && line.phase === 'running'
      ? { ...line, phase, text: `${line.label ?? 'Tool'} — ${PHASE_TEXT[phase]}` }
      : line))
  }

  function noteStopped() {
    if (stopped.current) return
    stopped.current = true
    finishPending('stopped')
    append('note', 'Agent stopped')
  }

  function appendToken(raw: string) {
    const text = cleanToken(raw)
    if (!text) return
    gotText.current = true
    const id = agentLineId.current ?? ++sequence.current
    agentLineId.current = id
    setLines(current => {
      const last = current[current.length - 1]
      if (last?.id === id && last.role === 'agent') {
        return [...current.slice(0, -1), { ...last, text: last.text + text }]
      }
      return [...current, { id, role: 'agent', text }]
    })
  }

  async function answerQuestion(questions: unknown) {
    const list = Array.isArray(questions) ? questions : []
    const promptText = list.map((item: { question?: string; header?: string }) =>
      item.question ?? item.header ?? '').join('\n')
    const answer = window.prompt(promptText || 'Answer') ?? ''
    await fetch(`${AGENT_BASE_URL}/api/session/${encodeURIComponent(sessionId)}/answer`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ answer }),
    }).catch(() => {})
  }

  function stop() {
    if (!busy) return
    controller.current?.abort()
    noteStopped()
    void fetch(`${AGENT_BASE_URL}/api/session/${encodeURIComponent(sessionId)}/interrupt`, {
      method: 'POST',
    }).catch(() => {})
  }

  async function send(event?: FormEvent) {
    event?.preventDefault()
    const message = input.trim()
    if (!message || busy) return
    setInput('')
    setBusy(true)
    setStatus('')
    gotText.current = false
    stopped.current = false
    agentLineId.current = null
    pending.current = {}
    append('user', message)
    const active = new AbortController()
    controller.current = active
    try {
      const response = await fetch(`${AGENT_BASE_URL}/api/chat`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ message, session_id: sessionId, agent: 'build' }),
        signal: active.signal,
      })
      if (!response.ok || !response.body) throw new Error(`agent HTTP ${response.status}`)
      const reader = response.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      for (;;) {
        const { value, done } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        let boundary = buffer.indexOf('\n')
        while (boundary >= 0) {
          const raw = buffer.slice(0, boundary)
          buffer = buffer.slice(boundary + 1)
          boundary = buffer.indexOf('\n')
          if (!raw.startsWith('data: ')) continue
          let item: Record<string, unknown>
          try { item = JSON.parse(raw.slice(6)) } catch { continue }
          const kind = item.type
          if (kind === 'token') appendToken(String(item.text ?? ''))
          else if (kind === 'tool_start') appendTool(String(item.name ?? 'tool'))
          else if (kind === 'tool_end') updateTool(String(item.name ?? 'tool'), item.ok === false ? 'failed' : 'done')
          else if (kind === 'cancelled') noteStopped()
          else if (kind === 'question') void answerQuestion(item.questions)
          else if (kind === 'error') append('note', String(item.error ?? 'error'))
          else if (kind === 'done' && !gotText.current && !stopped.current) {
            const text = String(item.text ?? '')
            if (text) append('agent', text)
          }
        }
      }
    } catch (error) {
      if (!active.signal.aborted) setStatus(error instanceof Error ? error.message : String(error))
    } finally {
      controller.current = null
      setBusy(false)
    }
  }

  return (
    <div className="hw-agent-dock" data-active={active}>
      <div className="hw-agent-log" ref={scrollRef} aria-label="Agent conversation">
        {lines.length === 0 && (
          <p className="hw-agent-empty">Ask the agent about this project. WireUp tools are connected automatically.</p>
        )}
        {lines.map(line => (
          <div
            key={line.id}
            className={line.role === 'tool'
              ? `hw-agent-tool hw-agent-tool-${line.phase ?? 'running'}`
              : `hw-agent-${line.role}`}
          >
            {line.text}
          </div>
        ))}
        {status && <p className="hw-agent-status">{status} — start it with <code>./run.sh</code> in langgraph-agent.</p>}
      </div>
      <form className="hw-agent-input" onSubmit={event => void send(event)}>
        <input value={input} onChange={event => setInput(event.target.value)} placeholder="Ask the agent…" aria-label="Agent message" />
        <button disabled={busy || !input.trim()} aria-label="Send to agent">Send</button>
        {busy && <button type="button" className="hw-agent-stop" onClick={stop} aria-label="Stop agent">Stop</button>}
      </form>
    </div>
  )
}
