import { apiHeaders, apiUrl } from './api-base'

const sessions = new Map<string, string>()
const pending = new Map<string, Promise<string>>()

function encode(text: string): string {
  const bytes = new TextEncoder().encode(text)
  let binary = ''
  for (const byte of bytes) binary += String.fromCharCode(byte)
  return btoa(binary)
}

async function createSession(projectId: string): Promise<string> {
  const endpoint = `/api/hardware/project/${encodeURIComponent(projectId)}/terminal`
  const response = await fetch(apiUrl(endpoint), { method: 'POST', headers: apiHeaders({ 'Content-Type': 'application/json' }) })
  const body = await response.text().catch(() => '')
  if (!response.ok) throw new Error(body || `Terminal unavailable (${response.status})`)
  const data = JSON.parse(body) as { session?: string }
  if (!data.session) throw new Error('Terminal did not return a session id.')

  // Start opencode immediately, while the workspace splash is still up.
  await fetch(apiUrl(`${endpoint}/${encodeURIComponent(data.session)}/input`), {
    method: 'POST',
    headers: apiHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ data: encode('opencode\r') }),
  }).catch(() => {})

  return data.session
}

/** Start (or reattach to) the background terminal for a project. */
export function startBackgroundTerminal(projectId: string): Promise<string> {
  const existing = sessions.get(projectId)
  if (existing) return Promise.resolve(existing)
  const inFlight = pending.get(projectId)
  if (inFlight) return inFlight
  const next = createSession(projectId)
  pending.set(projectId, next)
  void next.finally(() => pending.delete(projectId))
  return next
}

export function getBackgroundTerminal(projectId: string): string | null {
  return sessions.get(projectId) ?? null
}

export function closeAllBackgroundTerminals(): void {
  for (const [projectId, session] of sessions.entries()) {
    void fetch(apiUrl(`/api/hardware/project/${encodeURIComponent(projectId)}/terminal/${encodeURIComponent(session)}`), {
      method: 'DELETE',
      headers: apiHeaders(),
      keepalive: true,
    }).catch(() => {})
  }
  sessions.clear()
}
