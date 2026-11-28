import { apiHeaders, apiUrl } from './api-base'

const sessions = new Map<string, string>()
const pending = new Map<string, Promise<string>>()
const injectedPrompts = new Set<string>()

// Only used if a prompt arrives after the terminal was already created. The
// startup flow types its first prompt interactively and marks that message as
// injected, so the fallback below becomes a no-op in that case.
const FALLBACK_TYPE_DELAY_MS = 300
const OPENCODE_START_WAIT_MS = 2200
const NEW_COMMAND_DELAY_MS = 350
const NEW_SESSION_WAIT_MS = 900

/** Stable WireUp label for the project-bound chat session shown in the dock. */
export function opencodeSessionId(projectId: string): string {
  return `ses_wireup_${projectId.replace(/[^A-Za-z0-9_-]/g, '')}`
}

function endpoint(projectId: string): string {
  return `/api/hardware/project/${encodeURIComponent(projectId)}/terminal`
}

function encode(text: string): string {
  const bytes = new TextEncoder().encode(text)
  let binary = ''
  for (const byte of bytes) binary += String.fromCharCode(byte)
  return btoa(binary)
}

function sleep(ms: number): Promise<void> {
  return new Promise(resolve => setTimeout(resolve, ms))
}

async function post(projectId: string, session: string, data: string): Promise<void> {
  await fetch(apiUrl(`${endpoint(projectId)}/${encodeURIComponent(session)}/input`), {
    method: 'POST',
    headers: apiHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ data: encode(data) }),
  }).catch(() => {})
}

function buildMessage(projectId: string, prompt: string, cwd?: string): string {
  const request = prompt.trim()
  return [
    `You are working in WireUp project ${projectId}.`,
    cwd ? `Your project root is ${cwd}.` : 'Your project root is the directory this terminal opened in.',
    'Create and edit files ONLY inside this project root, in wireup-files, android-files or website-files.',
    'Never write to, read from, or assume paths in any other folder under wireup-projects.',
    'Use paths relative to this project root and ignore any earlier context that referred to another project.',
    'Before doing any work, first talk with me and keep clarifying until you have completely understood the basic first step of this request.',
    'Do not implement anything until that step is clear. Then begin with only that first step.',
    `My request: ${request}`,
  ].join(' ').replace(/\s+/g, ' ').trim()
}

async function typePrompt(projectId: string, session: string, prompt: string, cwd?: string): Promise<void> {
  const message = buildMessage(projectId, prompt, cwd)
  const key = `${session}\u0000${message}`
  if (injectedPrompts.has(key)) return
  injectedPrompts.add(key)
  await sleep(FALLBACK_TYPE_DELAY_MS)
  await post(projectId, session, message)
  await sleep(120)
  await post(projectId, session, '\r')
}

async function createSession(projectId: string, prompt?: string): Promise<string> {
  const response = await fetch(apiUrl(endpoint(projectId)), {
    method: 'POST',
    headers: apiHeaders({ 'Content-Type': 'application/json' }),
  })
  const body = await response.text().catch(() => '')
  if (!response.ok) throw new Error(body || `Terminal unavailable (${response.status})`)
  const data = JSON.parse(body) as { session?: string; cwd?: string }
  if (!data.session) throw new Error('Terminal did not return a session id.')

  sessions.set(projectId, data.session)

  // Interactive startup: OpenCode runs in the project root, /new creates a
  // clean session, then the first request is typed into that session. This
  // avoids the --session/--prompt startup edge cases while keeping the PTY,
  // files and MCP config bound to this project.
  await post(projectId, data.session, 'opencode --auto .\r')
  await sleep(OPENCODE_START_WAIT_MS)
  // The command palette opens on `/new`; Enter confirms the highlighted action.
  await post(projectId, data.session, '/new')
  await sleep(NEW_COMMAND_DELAY_MS)
  await post(projectId, data.session, '\r')
  await sleep(NEW_SESSION_WAIT_MS)

  const startupMessage = prompt?.trim() ? buildMessage(projectId, prompt, data.cwd) : null
  if (startupMessage) {
    await post(projectId, data.session, startupMessage)
    await sleep(120)
    await post(projectId, data.session, '\r')
    // Prevent the late-prompt fallback from typing the same message a second time.
    injectedPrompts.add(`${data.session}\u0000${startupMessage}`)
  }
  return data.session
}

/** Start (or reattach to) the background terminal for a project. */
export function startBackgroundTerminal(projectId: string, prompt?: string): Promise<string> {
  const attach = (session: string) => {
    if (prompt?.trim()) void typePrompt(projectId, session, prompt)
    return session
  }

  const existing = sessions.get(projectId)
  if (existing) return Promise.resolve(attach(existing))

  const inFlight = pending.get(projectId)
  if (inFlight) return inFlight.then(attach)

  const next = createSession(projectId, prompt)
  pending.set(projectId, next)
  void next.finally(() => { if (pending.get(projectId) === next) pending.delete(projectId) }).catch(() => {})
  return next
}

export function getBackgroundTerminal(projectId: string): string | null {
  return sessions.get(projectId) ?? null
}

export function closeAllBackgroundTerminals(): void {
  for (const [projectId, session] of sessions.entries()) {
    void fetch(apiUrl(`${endpoint(projectId)}/${encodeURIComponent(session)}`), {
      method: 'DELETE',
      headers: apiHeaders(),
      keepalive: true,
    }).catch(() => {})
  }
  sessions.clear()
}
