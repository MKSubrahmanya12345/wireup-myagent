import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { FormEvent, KeyboardEvent as ReactKeyboardEvent, ReactNode } from 'react'
import {
  Activity, ArrowDown, ArrowUp, Bot, Cable, Check, ChevronRight, CircleCheck, CircleSlash, CircleX,
  CircuitBoard, ClipboardList, CodeXml, Copy, Cpu, FileText, Globe, Hammer, Lightbulb, ListTodo,
  LoaderCircle, MessageCircleQuestion, Package, Play, RotateCw, Search, Sparkles, Square, SquarePen,
  Terminal, TriangleAlert, Wrench, X, Zap,
} from 'lucide-react'
import type { LucideIcon } from 'lucide-react'
import { AGENT_BASE_URL } from '@/lib/api-base'
import { Markdown } from './agent-markdown'
import './agent-dock.css'

/* ── Types ─────────────────────────────────────────────────────────────── */

type ToolPhase = 'running' | 'done' | 'failed' | 'stopped'
type AgentMode = 'build' | 'plan'

type ToolItem = {
  kind: 'tool'
  id: number
  name: string
  label: string
  detail: string
  args?: string
  result?: string
  phase: ToolPhase
  startedAt: number
  endedAt?: number
}

type Item =
  | { kind: 'user'; id: number; text: string; answer?: boolean }
  | { kind: 'agent'; id: number; text: string }
  | ToolItem
  | { kind: 'note'; id: number; text: string; tone: 'info' | 'error' | 'stopped' }
  | { kind: 'meta'; id: number; elapsedMs?: number; tokens?: number; tools: number }

type QuestionOption = { label: string; description?: string }
type Question = { header?: string; question: string; options: QuestionOption[]; multiple?: boolean }
type PendingQuestion = { id: number; questions: Question[] }

type HealthState = 'checking' | 'online' | 'degraded' | 'offline'
type Health = { state: HealthState; model?: string; mcp?: boolean; tools?: number; detail?: string }

type AgentDockProps = {
  projectId: string | null
  active: boolean
  initialPrompt?: string
}

type RenderRow =
  | { type: 'item'; item: Exclude<Item, ToolItem> }
  | { type: 'tools'; id: number; items: ToolItem[] }

/* ── Constants ─────────────────────────────────────────────────────────── */

/** The hosted agent uses an HttpOnly cookie, never a user-facing token. */
function agentSignInUrl(): string {
  const next = typeof window === 'undefined' ? '/' : window.location.href
  return `${AGENT_BASE_URL}/login?next=${encodeURIComponent(next)}`
}

const STORAGE_PREFIX = 'wireup-agent:v2:'
const MAX_STORED_ITEMS = 240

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
  task: 'Delegating task',
  skill: 'Loading skill',
  todo: 'Updating tasks',
  todo_write: 'Updating tasks',
  question: 'Asking you',
}

/** Read-only WireUp tools; anything else that starts with wireup_ may change the project. */
const READ_ONLY_TOOL = /^wireup_(status|list|read|search|get|analyze|validate|calculator|probe|verify|request|generate_bom)/

/** Preferred argument keys to summarise a tool call in one line. */
const DETAIL_KEYS = ['query', 'description', 'component_type', 'type', 'name', 'component', 'component_id', 'id', 'board', 'path', 'file', 'filename', 'pattern', 'command', 'expression', 'url', 'library', 'pin', 'message', 'text']

const SUGGESTIONS: Array<{ icon: LucideIcon; label: string; prompt: string }> = [
  { icon: Zap, label: 'Blink an LED', prompt: 'Add an LED with a current-limiting resistor on a free digital pin, wire it up and write firmware that blinks it once per second. Then compile and run the simulation.' },
  { icon: CircuitBoard, label: 'Review my wiring', prompt: 'Review the current circuit for wiring mistakes, floating inputs, missing resistors and power problems. List each issue with a fix.' },
  { icon: Wrench, label: 'Fix compile errors', prompt: 'Compile the firmware, read the compiler errors and fix them until it builds cleanly.' },
  { icon: CodeXml, label: 'Explain the firmware', prompt: 'Read the current firmware and explain what it does, section by section, and how it maps to the wired pins.' },
  { icon: ClipboardList, label: 'Parts list', prompt: 'Generate a bill of materials for this project as a table with quantities and notes.' },
]

/* ── Helpers ───────────────────────────────────────────────────────────── */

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

function toolIcon(name: string): LucideIcon {
  if (name === 'subagent' || name === 'task') return Bot
  if (/question/.test(name)) return MessageCircleQuestion
  if (/todo/.test(name)) return ListTodo
  if (/wire|connect/.test(name)) return Cable
  if (/component|board|circuit|preflight|validate|bom/.test(name)) return CircuitBoard
  if (/compile|compiler/.test(name)) return Hammer
  if (/firmware/.test(name)) return CodeXml
  if (/run_simulation/.test(name)) return Play
  if (/simulation|testbench|verify|instrument|probe/.test(name)) return Activity
  if (/serial|shell|command|execute/.test(name)) return Terminal
  if (/librar/.test(name)) return Package
  if (/web|fetch|endpoint|publish|hosted/.test(name)) return Globe
  if (/search|grep|glob|find/.test(name)) return Search
  if (/read|write|edit|patch|file|directory/.test(name)) return FileText
  if (/calculator/.test(name)) return Cpu
  if (/skill/.test(name)) return Lightbulb
  return Wrench
}

function truncate(text: string, max: number): string {
  const flat = text.replace(/\s+/g, ' ').trim()
  return flat.length > max ? `${flat.slice(0, max - 1)}…` : flat
}

function toolDetail(args: string | undefined): string {
  if (!args) return ''
  let parsed: unknown
  try { parsed = JSON.parse(args) } catch { parsed = null }
  if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
    const record = parsed as Record<string, unknown>
    for (const key of DETAIL_KEYS) {
      const value = record[key]
      if (typeof value === 'string' && value.trim()) return truncate(value, 64)
      if (typeof value === 'number') return String(value)
    }
    if (record.from && record.to) return truncate(`${JSON.stringify(record.from)} → ${JSON.stringify(record.to)}`, 64)
    return ''
  }
  const match = /"(?:query|name|path|type|command|board)"\s*:\s*"([^"]{1,80})/.exec(args)
  return match ? truncate(match[1], 64) : ''
}

function prettyPayload(raw: string | undefined): string {
  if (!raw) return ''
  const text = raw.trim()
  if (!text) return ''
  if (text.startsWith('{') || text.startsWith('[')) {
    try { return JSON.stringify(JSON.parse(text), null, 2) } catch { /* fall through */ }
  }
  return text
}

function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms < 0) return ''
  if (ms < 1000) return `${Math.max(1, Math.round(ms))} ms`
  const seconds = ms / 1000
  if (seconds < 60) return `${seconds < 10 ? seconds.toFixed(1) : Math.round(seconds)} s`
  const minutes = Math.floor(seconds / 60)
  return `${minutes}m ${String(Math.round(seconds % 60)).padStart(2, '0')}s`
}

function formatTokens(count: number): string {
  if (count < 1000) return String(count)
  return `${(count / 1000).toFixed(count < 10_000 ? 1 : 0)}k`
}

function normalizeQuestions(raw: unknown): Question[] {
  const list = Array.isArray(raw) ? raw : raw && typeof raw === 'object' ? [raw] : typeof raw === 'string' ? [{ question: raw }] : []
  return list.map((entry): Question | null => {
    if (typeof entry === 'string') return { question: entry, options: [] }
    if (!entry || typeof entry !== 'object') return null
    const record = entry as Record<string, unknown>
    const question = String(record.question ?? record.text ?? record.header ?? '').trim()
    const rawOptions = Array.isArray(record.options) ? record.options : Array.isArray(record.choices) ? record.choices : []
    const options = rawOptions.map((option): QuestionOption | null => {
      if (typeof option === 'string') return { label: option }
      if (option && typeof option === 'object') {
        const value = option as Record<string, unknown>
        const label = String(value.label ?? value.value ?? value.text ?? '').trim()
        return label ? { label, description: value.description ? String(value.description) : undefined } : null
      }
      return null
    }).filter((option): option is QuestionOption => option !== null)
    const header = record.header && record.header !== question ? String(record.header) : undefined
    return question || options.length ? { header, question: question || 'Choose an option', options, multiple: Boolean(record.multiple ?? record.multiSelect) } : null
  }).filter((entry): entry is Question => entry !== null)
}

function modelName(health: Record<string, unknown>): string | undefined {
  const model = health.model as Record<string, unknown> | undefined
  if (!model || typeof model !== 'object') return undefined
  const selection = String(model.selection ?? '').toLowerCase()
  const bedrock = model.bedrock_model ? String(model.bedrock_model) : ''
  const openai = model.openai_model ? String(model.openai_model) : ''
  const pick = selection.includes('bedrock') ? bedrock
    : selection.includes('openai') ? openai
    : model.openai_configured ? openai
    : model.bedrock_configured ? bedrock
    : openai || bedrock
  if (!pick) return undefined
  // Bedrock ids look like "us.anthropic.claude-sonnet-4-5-v1:0"; keep the readable tail.
  return pick.split('/').pop()!.replace(/^(?:[a-z]{2,4}\.)?(?:anthropic|amazon|meta|mistral|cohere|ai21|deepseek|qwen|openai|writer)\./, '').replace(/[:@].*$/, '')
}

function loadItems(key: string): Item[] {
  try {
    const raw = window.sessionStorage.getItem(STORAGE_PREFIX + key)
    if (!raw) return []
    const parsed = JSON.parse(raw) as Item[]
    if (!Array.isArray(parsed)) return []
    // Anything still "running" belongs to a run that no longer streams to us.
    return parsed.map(item => item.kind === 'tool' && item.phase === 'running' ? { ...item, phase: 'stopped' as const } : item)
  } catch {
    return []
  }
}

function saveItems(key: string, items: Item[]) {
  try {
    if (items.length === 0) window.sessionStorage.removeItem(STORAGE_PREFIX + key)
    else window.sessionStorage.setItem(STORAGE_PREFIX + key, JSON.stringify(items.slice(-MAX_STORED_ITEMS)))
  } catch { /* storage full or unavailable — the transcript simply won't persist */ }
}

function loadConversation(projectKey: string): { epoch: string; mode: AgentMode } {
  try {
    const raw = window.sessionStorage.getItem(`${STORAGE_PREFIX}conversation:${projectKey}`)
    const parsed = raw ? JSON.parse(raw) as { epoch?: string; mode?: AgentMode } : {}
    return { epoch: typeof parsed.epoch === 'string' ? parsed.epoch : '', mode: parsed.mode === 'plan' ? 'plan' : 'build' }
  } catch {
    return { epoch: '', mode: 'build' }
  }
}

function saveConversation(projectKey: string, value: { epoch: string; mode: AgentMode }) {
  try { window.sessionStorage.setItem(`${STORAGE_PREFIX}conversation:${projectKey}`, JSON.stringify(value)) } catch { /* ignore */ }
}

function nextSequence(items: Item[]): number {
  return items.reduce((max, item) => Math.max(max, item.id), 0)
}

/* ── Small presentational pieces ───────────────────────────────────────── */

function CopyButton({ text, label = 'Copy' }: { text: string; label?: string }) {
  const [copied, setCopied] = useState(false)
  return (
    <button
      type="button"
      className="hw-ad-icon-btn"
      aria-label={copied ? 'Copied' : label}
      title={copied ? 'Copied' : label}
      onClick={() => {
        void navigator.clipboard?.writeText(text).then(() => {
          setCopied(true)
          window.setTimeout(() => setCopied(false), 1400)
        }).catch(() => {})
      }}
    >
      {copied ? <Check size={12} /> : <Copy size={12} />}
    </button>
  )
}

function PhaseIcon({ phase }: { phase: ToolPhase }) {
  if (phase === 'running') return <LoaderCircle size={13} className="hw-ad-spin" aria-label="Running" />
  if (phase === 'done') return <CircleCheck size={13} aria-label="Done" />
  if (phase === 'failed') return <CircleX size={13} aria-label="Failed" />
  return <CircleSlash size={13} aria-label="Stopped" />
}

function ToolRow({ tool, now }: { tool: ToolItem; now: number }) {
  const [open, setOpen] = useState(false)
  const Icon = toolIcon(tool.name)
  const elapsed = (tool.endedAt ?? (tool.phase === 'running' ? now : tool.startedAt)) - tool.startedAt
  const args = prettyPayload(tool.args)
  const result = prettyPayload(tool.result)
  const expandable = Boolean(args || result)
  return (
    <li className="hw-ad-tool" data-phase={tool.phase} data-open={open || undefined}>
      <button
        type="button"
        className="hw-ad-tool-head"
        onClick={() => expandable && setOpen(value => !value)}
        aria-expanded={expandable ? open : undefined}
        disabled={!expandable}
        title={tool.name}
      >
        <span className="hw-ad-tool-state"><PhaseIcon phase={tool.phase} /></span>
        <Icon size={13} className="hw-ad-tool-icon" aria-hidden />
        <span className="hw-ad-tool-label">{tool.label}</span>
        {tool.detail && <span className="hw-ad-tool-detail">{tool.detail}</span>}
        <span className="hw-ad-tool-time">{tool.phase === 'running' || tool.endedAt ? formatDuration(elapsed) : ''}</span>
        {expandable && <ChevronRight size={12} className="hw-ad-tool-chevron" aria-hidden />}
      </button>
      {open && (
        <div className="hw-ad-tool-body">
          {args && (
            <section>
              <header><span>Input</span><CopyButton text={args} label="Copy input" /></header>
              <pre>{args}</pre>
            </section>
          )}
          {result && (
            <section>
              <header><span>{tool.phase === 'failed' ? 'Error' : 'Output'}</span><CopyButton text={result} label="Copy output" /></header>
              <pre>{result}</pre>
            </section>
          )}
        </div>
      )}
    </li>
  )
}

function ToolGroup({ tools, now, live }: { tools: ToolItem[]; now: number; live: boolean }) {
  const running = tools.some(tool => tool.phase === 'running')
  const failed = tools.filter(tool => tool.phase === 'failed').length
  const collapsible = tools.length > 3
  const [expanded, setExpanded] = useState<boolean | null>(null)
  const open = expanded ?? (!collapsible || running || live)
  const first = tools[0]?.startedAt ?? now
  const last = Math.max(...tools.map(tool => tool.endedAt ?? (tool.phase === 'running' ? now : tool.startedAt)))
  const visible = open ? tools : tools.slice(-1)
  return (
    <div className="hw-ad-tools" data-running={running || undefined}>
      {collapsible && (
        <button type="button" className="hw-ad-tools-summary" onClick={() => setExpanded(!open)} aria-expanded={open}>
          <ChevronRight size={12} className="hw-ad-tool-chevron" aria-hidden />
          <span>{running ? 'Working' : 'Used'} {tools.length} tools</span>
          {failed > 0 && <span className="hw-ad-tools-failed">{failed} failed</span>}
          <span className="hw-ad-tool-time">{formatDuration(last - first)}</span>
        </button>
      )}
      <ul>
        {visible.map(tool => <ToolRow key={tool.id} tool={tool} now={now} />)}
      </ul>
    </div>
  )
}

function QuestionCard({ pending, onAnswer, onSkip }: { pending: PendingQuestion; onAnswer: (answer: string) => void; onSkip: () => void }) {
  const [picked, setPicked] = useState<Record<number, string[]>>({})
  const [custom, setCustom] = useState('')
  const single = pending.questions.length === 1 && !pending.questions[0].multiple

  const toggle = (index: number, label: string, multiple: boolean) => {
    if (single && pending.questions[0].options.length) { onAnswer(label); return }
    setPicked(current => {
      const existing = current[index] ?? []
      const next = multiple
        ? existing.includes(label) ? existing.filter(value => value !== label) : [...existing, label]
        : existing[0] === label ? [] : [label]
      return { ...current, [index]: next }
    })
  }

  const submit = (event?: FormEvent) => {
    event?.preventDefault()
    const parts = pending.questions.map((question, index) => {
      const values = picked[index] ?? []
      if (!values.length) return ''
      return pending.questions.length > 1 ? `${question.header ?? question.question}: ${values.join(', ')}` : values.join(', ')
    }).filter(Boolean)
    if (custom.trim()) parts.push(custom.trim())
    if (parts.length) onAnswer(parts.join('\n'))
  }

  const hasSelection = Object.values(picked).some(values => values.length > 0) || custom.trim().length > 0

  return (
    <form className="hw-ad-question" onSubmit={submit} aria-label="Agent question">
      <header>
        <span className="hw-ad-question-badge"><MessageCircleQuestion size={13} /></span>
        <strong>The agent needs your input</strong>
        <button type="button" className="hw-ad-icon-btn" onClick={onSkip} aria-label="Let the agent decide" title="Let the agent decide"><X size={13} /></button>
      </header>
      <div className="hw-ad-question-list">
        {pending.questions.map((question, index) => (
          <fieldset key={index}>
            {question.header && <legend>{question.header}</legend>}
            <p>{question.question}</p>
            {question.options.length > 0 && (
              <div className="hw-ad-options" role={question.multiple ? 'group' : 'radiogroup'}>
                {question.options.map(option => {
                  const selected = (picked[index] ?? []).includes(option.label)
                  return (
                    <button
                      type="button"
                      key={option.label}
                      className="hw-ad-option"
                      data-selected={selected || undefined}
                      aria-pressed={selected}
                      title={option.description}
                      onClick={() => toggle(index, option.label, Boolean(question.multiple))}
                    >
                      <span className="hw-ad-option-main">
                        {question.multiple && <span className="hw-ad-check" aria-hidden>{selected && <Check size={10} />}</span>}
                        {option.label}
                      </span>
                      {option.description && <small>{option.description}</small>}
                    </button>
                  )
                })}
              </div>
            )}
          </fieldset>
        ))}
      </div>
      <div className="hw-ad-question-reply">
        <input
          value={custom}
          onChange={event => setCustom(event.target.value)}
          placeholder={pending.questions.some(question => question.options.length) ? 'Or type your own answer…' : 'Type your answer…'}
          aria-label="Your answer"
          autoFocus
        />
        <button type="submit" className="hw-ad-primary" disabled={!hasSelection}>Answer</button>
      </div>
      <small className="hw-ad-question-hint">If you don't answer soon, the agent picks the best option and continues.</small>
    </form>
  )
}

/* ── Main component ────────────────────────────────────────────────────── */

/** Chat panel for the local LangGraph agent, bound to the current project. */
export function AgentDock({ projectId, active, initialPrompt }: AgentDockProps) {
  const projectKey = projectId ?? 'global'
  const [conversationState, setConversationState] = useState(() => ({ key: projectKey, ...loadConversation(projectKey) }))
  const conversation = conversationState.key === projectKey ? conversationState : { key: projectKey, ...loadConversation(projectKey) }
  const setConversation = (next: { epoch: string; mode: AgentMode }) => {
    saveConversation(projectKey, next)
    setConversationState({ key: projectKey, ...next })
  }
  const sessionId = `wireup-${projectKey}${conversation.epoch ? `-${conversation.epoch}` : ''}`

  const [items, setItems] = useState<Item[]>(() => loadItems(sessionId))
  const [itemsSession, setItemsSession] = useState(sessionId)
  const [input, setInput] = useState('')
  const [busy, setBusy] = useState(false)
  const [runStartedAt, setRunStartedAt] = useState<number | null>(null)
  const [runTokens, setRunTokens] = useState(0)
  const [connectionError, setConnectionError] = useState('')
  const [needsAgentLogin, setNeedsAgentLogin] = useState(false)
  const [question, setQuestion] = useState<PendingQuestion | null>(null)
  const [health, setHealth] = useState<Health>({ state: 'checking' })
  const [now, setNow] = useState(() => Date.now())
  const [showJump, setShowJump] = useState(false)

  const sequence = useRef(nextSequence(items))
  const gotText = useRef(false)
  const stopped = useRef(false)
  const agentLineId = useRef<number | null>(null)
  const pending = useRef<Record<string, number[]>>({})
  const controller = useRef<AbortController | null>(null)
  const scrollRef = useRef<HTMLDivElement | null>(null)
  const inputRef = useRef<HTMLTextAreaElement | null>(null)
  const stickToBottom = useRef(true)
  const turnTools = useRef(0)
  const turnTokens = useRef(0)
  const lastPrompt = useRef('')
  const initialPromptSent = useRef('')

  /* Session switch (project change or "new chat") → swap transcripts during
     render so the old transcript is never persisted under the new session. */
  if (itemsSession !== sessionId) {
    setItemsSession(sessionId)
    setItems(loadItems(sessionId))
    setQuestion(null)
    setConnectionError('')
  }

  useEffect(() => {
    controller.current?.abort()
    agentLineId.current = null
    pending.current = {}
  }, [sessionId])

  useEffect(() => {
    sequence.current = Math.max(sequence.current, nextSequence(items))
  }, [items])

  /* Persist when idle (avoids rewriting storage on every streamed token). */
  useEffect(() => {
    if (!busy && itemsSession === sessionId) saveItems(sessionId, items)
  }, [busy, items, itemsSession, sessionId])

  useEffect(() => () => controller.current?.abort(), [])

  // Sign-in opens the agent's own login page. When the user comes back to the
  // launcher, clear the prompt as soon as the cookie session is valid.
  useEffect(() => {
    if (!needsAgentLogin) return
    const onFocus = () => {
      void fetch(`${AGENT_BASE_URL}/api/me`, { credentials: 'include' })
        .then(response => { if (response.ok) setNeedsAgentLogin(false) })
        .catch(() => {})
    }
    window.addEventListener('focus', onFocus)
    return () => window.removeEventListener('focus', onFocus)
  }, [needsAgentLogin])

  /* Clock for live durations. */
  useEffect(() => {
    if (!busy) return
    setNow(Date.now())
    const timer = window.setInterval(() => setNow(Date.now()), 500)
    return () => window.clearInterval(timer)
  }, [busy])

  /* Health check: on open, then gently while visible. */
  const checkHealth = useCallback(async () => {
    try {
      const response = await fetch(`${AGENT_BASE_URL}/health`, { signal: AbortSignal.timeout(4000), credentials: 'include' })
      if (!response.ok) throw new Error(`HTTP ${response.status}`)
      const data = await response.json() as Record<string, unknown>
      const mcp = Boolean((data.mcp as Record<string, unknown> | undefined)?.connected)
      const modelError = data.model_error ? String(data.model_error) : ''
      setHealth({
        state: mcp && !modelError ? 'online' : 'degraded',
        model: modelName(data),
        mcp,
        tools: typeof data.tools === 'number' ? data.tools : undefined,
        detail: modelError || (!mcp ? 'WireUp tools are not connected yet' : undefined),
      })
    } catch {
      setHealth({ state: 'offline', detail: `No agent server at ${AGENT_BASE_URL}` })
    }
  }, [])

  useEffect(() => {
    if (!active || busy) return
    void checkHealth()
    const timer = window.setInterval(() => void checkHealth(), 20_000)
    return () => window.clearInterval(timer)
  }, [active, busy, checkHealth])

  /* Scrolling: follow the stream only while the user is at the bottom. */
  const onScroll = () => {
    const element = scrollRef.current
    if (!element) return
    const distance = element.scrollHeight - element.scrollTop - element.clientHeight
    stickToBottom.current = distance < 56
    setShowJump(distance > 160)
  }

  const scrollToBottom = (smooth = false) => {
    const element = scrollRef.current
    if (!element) return
    element.scrollTo({ top: element.scrollHeight, behavior: smooth ? 'smooth' : 'auto' })
    stickToBottom.current = true
    setShowJump(false)
  }

  useLayoutEffect(() => {
    if (active && stickToBottom.current) scrollToBottom()
  }, [items, question, active, busy])

  /* Composer autosize. */
  useLayoutEffect(() => {
    const element = inputRef.current
    if (!element) return
    element.style.height = 'auto'
    element.style.height = `${Math.min(element.scrollHeight, 160)}px`
  }, [input, active])

  useEffect(() => {
    if (active) inputRef.current?.focus({ preventScroll: true })
  }, [active])

  /* ── Transcript mutations ── */

  const push = (item: Item) => setItems(current => [...current, item])

  function appendNote(text: string, tone: 'info' | 'error' | 'stopped') {
    push({ kind: 'note', id: ++sequence.current, text, tone })
  }

  function appendTool(name: string, args?: string) {
    const id = ++sequence.current
    agentLineId.current = null // text after a tool starts a fresh message below it
    turnTools.current += 1
    push({
      kind: 'tool',
      id,
      name,
      label: toolLabel(name),
      detail: toolDetail(args),
      args,
      phase: 'running',
      startedAt: Date.now(),
    })
    const queue = pending.current[name] ?? []
    queue.push(id)
    pending.current[name] = queue
  }

  function updateTool(name: string, phase: ToolPhase, result?: string) {
    const queue = pending.current[name]
    const id = queue?.shift()
    if (id === undefined) return
    if (queue && queue.length === 0) delete pending.current[name]
    const endedAt = Date.now()
    setItems(current => current.map(item => item.id === id && item.kind === 'tool'
      ? { ...item, phase, endedAt, result: result ?? item.result }
      : item))
    if (phase === 'done' && projectId && name.startsWith('wireup_') && !READ_ONLY_TOOL.test(name)) {
      window.dispatchEvent(new CustomEvent('wireup-project-updated', { detail: projectId }))
    }
  }

  function finishPending(phase: ToolPhase) {
    pending.current = {}
    const endedAt = Date.now()
    setItems(current => current.map(item => item.kind === 'tool' && item.phase === 'running'
      ? { ...item, phase, endedAt }
      : item))
  }

  function noteStopped() {
    if (stopped.current) return
    stopped.current = true
    finishPending('stopped')
    setQuestion(null)
    appendNote('Stopped by you', 'stopped')
  }

  function appendToken(raw: string) {
    const text = cleanToken(raw)
    if (!text) return
    gotText.current = true
    let id = agentLineId.current
    if (id === null) {
      id = ++sequence.current
      agentLineId.current = id
    }
    const target = id
    setItems(current => {
      const index = current.findIndex(item => item.id === target)
      if (index === -1) return [...current, { kind: 'agent', id: target, text }]
      const existing = current[index]
      if (existing.kind !== 'agent') return current
      const next = current.slice()
      next[index] = { ...existing, text: existing.text + text }
      return next
    })
  }

  /* ── Actions ── */

  async function answerQuestion(answer: string, silent = false) {
    setQuestion(null)
    if (!silent) push({ kind: 'user', id: ++sequence.current, text: answer, answer: true })
    await fetch(`${AGENT_BASE_URL}/api/session/${encodeURIComponent(sessionId)}/answer`, {
      method: 'POST',
      credentials: 'include',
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
      credentials: 'include',
    }).catch(() => {})
  }

  function newChat() {
    if (busy) return
    setConversation({ mode: conversation.mode, epoch: Date.now().toString(36) })
    setInput('')
    requestAnimationFrame(() => inputRef.current?.focus())
  }

  function switchMode(mode: AgentMode) {
    if (busy || mode === conversation.mode) return
    setConversation({ epoch: conversation.epoch, mode })
    if (items.length) appendNote(mode === 'plan' ? 'Plan mode — the agent will explore and propose, without editing files' : 'Build mode — the agent can edit the project', 'info')
  }

  async function send(text?: string) {
    const message = (text ?? input).trim()
    if (!message || busy) return
    if (text === undefined) setInput('')
    lastPrompt.current = message
    setBusy(true)
    setConnectionError('')
    setNeedsAgentLogin(false)
    setQuestion(null)
    const started = Date.now()
    setRunStartedAt(started)
    setRunTokens(0)
    gotText.current = false
    stopped.current = false
    agentLineId.current = null
    pending.current = {}
    turnTools.current = 0
    turnTokens.current = 0
    stickToBottom.current = true
    push({ kind: 'user', id: ++sequence.current, text: message })
    const run = new AbortController()
    controller.current = run
    let elapsedMs: number | undefined
    let finished = false
    try {
      const response = await fetch(`${AGENT_BASE_URL}/api/chat`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ message, session_id: sessionId, agent: conversation.mode, project_id: projectId }),
        signal: run.signal,
      })
      if (response.status === 401 || response.status === 403) {
        setNeedsAgentLogin(true)
        throw new Error('Agent sign-in required')
      }
      if (!response.ok || !response.body) throw new Error(`Agent server replied HTTP ${response.status}`)
      setHealth(current => current.state === 'offline' || current.state === 'checking' ? { ...current, state: 'online', detail: undefined } : current)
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
          let event: Record<string, unknown>
          try { event = JSON.parse(raw.slice(6)) } catch { continue }
          const kind = event.type
          if (kind === 'token') appendToken(String(event.text ?? ''))
          else if (kind === 'tool_start') {
            const name = String(event.name ?? 'tool')
            if (name !== 'question') appendTool(name, typeof event.args === 'string' ? event.args : undefined)
          } else if (kind === 'tool_end') {
            const name = String(event.name ?? 'tool')
            if (name !== 'question') updateTool(name, event.ok === false ? 'failed' : 'done', typeof event.result === 'string' ? event.result : undefined)
          } else if (kind === 'usage') {
            const usage = event.usage as Record<string, unknown> | undefined
            const total = Number(usage?.total_tokens ?? (Number(usage?.input_tokens ?? 0) + Number(usage?.output_tokens ?? 0)))
            if (Number.isFinite(total) && total > 0) {
              turnTokens.current += total
              setRunTokens(turnTokens.current)
            }
          } else if (kind === 'cancelled') noteStopped()
          else if (kind === 'question') {
            const questions = normalizeQuestions(event.questions)
            if (questions.length) setQuestion({ id: ++sequence.current, questions })
          } else if (kind === 'error') appendNote(String(event.error ?? 'Unknown error'), 'error')
          else if (kind === 'done') {
            finished = true
            if (typeof event.elapsed_ms === 'number') elapsedMs = event.elapsed_ms
            if (!gotText.current && !stopped.current) {
              const reply = String(event.text ?? '')
              if (reply) appendToken(reply)
            }
          }
        }
      }
      if (!stopped.current) finishPending(finished ? 'done' : 'stopped')
    } catch (error) {
      if (!run.signal.aborted) {
        finishPending('failed')
        const messageText = error instanceof Error ? error.message : String(error)
        setConnectionError(/fetch|network|load failed/i.test(messageText) ? `Can't reach the agent server at ${AGENT_BASE_URL}` : messageText)
        setHealth({ state: 'offline', detail: `No agent server at ${AGENT_BASE_URL}` })
      }
    } finally {
      if (controller.current === run) controller.current = null
      if (!stopped.current && !run.signal.aborted && (gotText.current || turnTools.current > 0)) {
        push({
          kind: 'meta',
          id: ++sequence.current,
          elapsedMs: elapsedMs ?? Date.now() - started,
          tokens: turnTokens.current || undefined,
          tools: turnTools.current,
        })
      }
      setQuestion(null)
      setBusy(false)
      setRunStartedAt(null)
    }
  }

  useEffect(() => {
    const prompt = initialPrompt?.trim()
    if (!active || !prompt || busy || !projectId) return
    if (initialPromptSent.current === prompt) return
    initialPromptSent.current = prompt
    void send(prompt)
  }, [active, busy, initialPrompt, projectId])

  function onComposerKey(event: ReactKeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault()
      void send()
    } else if (event.key === 'Escape' && busy) {
      event.preventDefault()
      stop()
    } else if (event.key === 'ArrowUp' && !input && lastPrompt.current) {
      event.preventDefault()
      setInput(lastPrompt.current)
    }
  }

  /* ── Derived view ── */

  const rows = useMemo<RenderRow[]>(() => {
    const out: RenderRow[] = []
    for (const item of items) {
      if (item.kind === 'tool') {
        const previous = out[out.length - 1]
        if (previous?.type === 'tools') previous.items.push(item)
        else out.push({ type: 'tools', id: item.id, items: [item] })
      } else {
        out.push({ type: 'item', item })
      }
    }
    return out
  }, [items])

  const lastItem = items[items.length - 1]
  const toolRunning = items.some(item => item.kind === 'tool' && item.phase === 'running')
  const streamingId = busy && lastItem?.kind === 'agent' ? lastItem.id : null
  const thinking = busy && !question && !toolRunning && streamingId === null
  const empty = items.length === 0
  const lastUserIndex = items.reduce((found, item, index) => item.kind === 'user' && !item.answer ? index : found, -1)
  const healthLabel = health.state === 'online' ? 'Connected'
    : health.state === 'degraded' ? 'Limited'
    : health.state === 'offline' ? 'Offline'
    : 'Connecting'

  const renderRow = (row: RenderRow, index: number): ReactNode => {
    if (row.type === 'tools') {
      return <ToolGroup key={`t${row.id}`} tools={row.items} now={now} live={busy && index === rows.length - 1} />
    }
    const item = row.item
    if (item.kind === 'user') {
      return (
        <div key={item.id} className="hw-ad-user" data-answer={item.answer || undefined}>
          {item.answer && <span className="hw-ad-user-tag"><MessageCircleQuestion size={11} /> Answer</span>}
          <div className="hw-ad-bubble">{item.text}</div>
        </div>
      )
    }
    if (item.kind === 'agent') {
      const live = item.id === streamingId
      return (
        <div key={item.id} className="hw-ad-agent" data-live={live || undefined}>
          <div className="hw-ad-agent-body">
            <Markdown text={item.text} streaming={live} />
          </div>
          {!live && (
            <div className="hw-ad-agent-actions">
              <CopyButton text={item.text} label="Copy reply" />
            </div>
          )}
        </div>
      )
    }
    if (item.kind === 'note') {
      const Icon = item.tone === 'error' ? TriangleAlert : item.tone === 'stopped' ? Square : Sparkles
      return (
        <div key={item.id} className="hw-ad-note" data-tone={item.tone} role={item.tone === 'error' ? 'alert' : undefined}>
          <Icon size={11} aria-hidden />
          <span>{item.text}</span>
        </div>
      )
    }
    const parts = [
      item.elapsedMs !== undefined ? formatDuration(item.elapsedMs) : '',
      item.tools ? `${item.tools} tool${item.tools === 1 ? '' : 's'}` : '',
      item.tokens ? `${formatTokens(item.tokens)} tokens` : '',
    ].filter(Boolean)
    return parts.length ? <div key={item.id} className="hw-ad-meta"><Check size={11} aria-hidden />{parts.join(' · ')}</div> : null
  }

  return (
    <div className="hw-agent-dock" data-active={active} data-busy={busy || undefined}>
      <header className="hw-ad-bar">
        <div className="hw-ad-identity" title={health.detail ?? healthLabel}>
          <span className="hw-ad-avatar" data-busy={busy || undefined}><Sparkles size={12} /></span>
          <strong>Agent</strong>
          <span className="hw-ad-health" data-state={health.state}>
            <i aria-hidden />
            <span>{healthLabel}</span>
          </span>
          {health.model && <span className="hw-ad-model" title={health.model}>{health.model}</span>}
        </div>

        <div className="hw-ad-modes" role="radiogroup" aria-label="Agent mode">
          {(['build', 'plan'] as const).map(mode => (
            <button
              key={mode}
              type="button"
              role="radio"
              aria-checked={conversation.mode === mode}
              data-selected={conversation.mode === mode || undefined}
              disabled={busy}
              onClick={() => switchMode(mode)}
              title={mode === 'build' ? 'Build — edits the circuit, firmware and files' : 'Plan — explores and proposes, read-only'}
            >
              {mode === 'build' ? <Hammer size={11} /> : <ClipboardList size={11} />}
              <span>{mode === 'build' ? 'Build' : 'Plan'}</span>
            </button>
          ))}
        </div>

        <div className="hw-ad-bar-end">
          {busy && runStartedAt !== null && (
            <span className="hw-ad-working">
              <LoaderCircle size={11} className="hw-ad-spin" />
              <span>{question ? 'Waiting for you' : 'Working'}</span>
              <b>{formatDuration(now - runStartedAt)}</b>
              {runTokens > 0 && <em>{formatTokens(runTokens)} tok</em>}
            </span>
          )}
          <button
            type="button"
            className="hw-ad-icon-btn"
            onClick={newChat}
            disabled={busy || empty}
            aria-label="New chat"
            title="New chat"
          >
            <SquarePen size={13} />
          </button>
        </div>
      </header>

      <div className="hw-ad-scroll" ref={scrollRef} onScroll={onScroll} role="log" aria-label="Agent conversation">
        <div className="hw-ad-thread">
          {empty ? (
            <div className="hw-ad-empty">
              <div className="hw-ad-hero">
                <span className="hw-ad-hero-icon"><Bot size={20} /></span>
                <div>
                  <h3>What should we build?</h3>
                  <p>
                    {conversation.mode === 'plan'
                      ? 'Plan mode explores this project and proposes changes without touching anything.'
                      : 'The agent can place parts, wire the circuit, write firmware, compile and run the simulator for this project.'}
                  </p>
                </div>
              </div>
              {health.state === 'offline' ? (
                <div className="hw-ad-offline" role="status">
                  <TriangleAlert size={14} aria-hidden />
                  <div>
                    <strong>Agent server isn't running</strong>
                    <span>Start it with <code>./run.sh</code> in <code>langgraph-agent</code>, then retry.</span>
                  </div>
                  <button type="button" onClick={() => { setHealth({ state: 'checking' }); void checkHealth() }}><RotateCw size={12} /> Retry</button>
                </div>
              ) : (
                <div className="hw-ad-suggestions">
                  {SUGGESTIONS.map(suggestion => (
                    <button key={suggestion.label} type="button" onClick={() => void send(suggestion.prompt)} disabled={busy} title={suggestion.prompt}>
                      <suggestion.icon size={13} aria-hidden />
                      <span>{suggestion.label}</span>
                    </button>
                  ))}
                </div>
              )}
            </div>
          ) : (
            rows.map(renderRow)
          )}

          {thinking && (
            <div className="hw-ad-thinking" aria-label="Agent is thinking">
              <span className="hw-ad-dots" aria-hidden><i /><i /><i /></span>
              <span>Thinking</span>
            </div>
          )}

          {connectionError && (
            <div className="hw-ad-error" role="alert">
              <TriangleAlert size={14} aria-hidden />
              <div>
                <strong>{connectionError}</strong>
                {needsAgentLogin ? (
                  <span>
                    <a href={agentSignInUrl()} target="_blank" rel="noopener noreferrer">
                      Sign in to the agent
                    </a>{' '}
                    with your email and password, then retry.
                  </span>
                ) : (
                  <span>Start it with <code>./run.sh</code> in <code>langgraph-agent</code>.</span>
                )}
              </div>
              {lastUserIndex >= 0 && (
                <button type="button" onClick={() => { setConnectionError(''); void send(lastPrompt.current) }}>
                  <RotateCw size={12} /> Retry
                </button>
              )}
            </div>
          )}
        </div>
        {showJump && (
          <button type="button" className="hw-ad-jump" onClick={() => scrollToBottom(true)} aria-label="Jump to latest" title="Jump to latest">
            <ArrowDown size={13} />
          </button>
        )}
      </div>

      {question && (
        <div className="hw-ad-question-wrap">
          <QuestionCard
            key={question.id}
            pending={question}
            onAnswer={answer => void answerQuestion(answer)}
            onSkip={() => void answerQuestion('Choose the best option and continue.', true)}
          />
        </div>
      )}

      <form
        className="hw-ad-composer"
        onSubmit={event => { event.preventDefault(); void send() }}
        onClick={event => { if (event.target === event.currentTarget) inputRef.current?.focus() }}
      >
        <div className="hw-ad-field">
          <textarea
            ref={inputRef}
            className="chat-composer-input hw-ad-input"
            rows={1}
            value={input}
            onChange={event => setInput(event.target.value)}
            onKeyDown={onComposerKey}
            placeholder={busy ? 'The agent is working… Esc to stop' : conversation.mode === 'plan' ? 'Ask for a plan…' : 'Ask the agent to build, wire, code or debug…'}
            aria-label="Agent message"
          />
          {busy ? (
            <button type="button" className="hw-ad-send" data-stop onClick={stop} aria-label="Stop agent" title="Stop (Esc)">
              <Square size={11} fill="currentColor" />
            </button>
          ) : (
            <button type="submit" className="hw-ad-send" disabled={!input.trim()} aria-label="Send to agent" title="Send (Enter)">
              <ArrowUp size={14} />
            </button>
          )}
        </div>
        <div className="hw-ad-hint">
          <span><kbd>Enter</kbd> send · <kbd>Shift</kbd>+<kbd>Enter</kbd> new line{busy ? <> · <kbd>Esc</kbd> stop</> : null}</span>
          <span>{health.tools ? `${health.tools} tools` : 'WireUp tools'} · {conversation.mode === 'plan' ? 'read-only' : 'can edit project'}</span>
        </div>
      </form>
    </div>
  )
}
