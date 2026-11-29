import { apiHeaders, apiUrl } from './api-base'

export type PrototypeTemplate = {
  id: string
  name: string
  description: string
  category: string
  slots: Array<{ id: string; type: string; required: boolean; description: string }>
}

export type PrototypeSignal = {
  name: string
  direction: 'input' | 'output' | 'bidirectional'
  signal_type: 'digital' | 'pwm' | 'analog' | 'serial' | 'i2c' | 'spi' | 'custom'
  component_id?: string | null
  pin?: string | null
  notes?: string | null
}

export type PrototypeMapping = {
  signal: string
  target: string
  target_type: 'actuator' | 'sensor' | 'body' | 'controller' | 'custom'
  transform?: Record<string, unknown>
  notes?: string | null
}

export type PrototypeManifest = {
  version: number
  project_id: string
  project_name?: string
  project_revision?: number
  board?: string | null
  firmware?: Record<string, unknown>
  components?: Array<Record<string, unknown>>
  wires?: Array<Record<string, unknown>>
  signals?: PrototypeSignal[]
  mechanical_requirements?: Array<Record<string, unknown>>
  test_intents?: Array<Record<string, unknown>>
  exported_at?: string
}

export type PhysicalPrototype = {
  id: string
  project_id: string
  user_id: string
  name: string
  template: string
  status: string
  manifest: PrototypeManifest
  mappings: PrototypeMapping[]
  scene: Record<string, unknown>
  adapter: Record<string, unknown>
  metadata: Record<string, unknown>
  created_at?: string | null
  updated_at?: string | null
}

export type PrototypeRun = {
  id: string
  prototype_id: string
  status: string
  scenario: Record<string, unknown>
  inputs: Record<string, unknown>
  observations: Record<string, unknown>
  assertions: Array<Record<string, unknown>>
  logs: Array<Record<string, unknown>>
  created_at?: string | null
  updated_at?: string | null
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(apiUrl(path), {
    ...init,
    headers: { ...apiHeaders({ 'Content-Type': 'application/json' }), ...init?.headers },
  })
  const body = await response.json().catch(() => null)
  if (!response.ok) {
    const detail = typeof body?.detail === 'string' ? body.detail : `Request failed (${response.status}).`
    throw new Error(detail)
  }
  return body as T
}

export const prototypeApi = {
  templates: () => request<{ templates: PrototypeTemplate[] }>('/api/prototypes/templates'),
  manifest: (projectId: string) => request<PrototypeManifest>('/api/prototypes/manifest', { method: 'POST', body: JSON.stringify({ project_id: projectId }) }),
  list: (projectId?: string) => request<{ prototypes: PhysicalPrototype[] }>(`/api/prototypes${projectId ? `?project_id=${encodeURIComponent(projectId)}` : ''}`),
  create: (payload: { project_id: string; name?: string; template?: string }) => request<PhysicalPrototype>('/api/prototypes', { method: 'POST', body: JSON.stringify(payload) }),
  get: (id: string) => request<PhysicalPrototype>(`/api/prototypes/${encodeURIComponent(id)}`),
  update: (id: string, payload: Partial<Pick<PhysicalPrototype, 'name' | 'template' | 'status' | 'mappings' | 'scene' | 'adapter' | 'metadata'>> & { test_intents?: Array<Record<string, unknown>> }) =>
    request<PhysicalPrototype>(`/api/prototypes/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  refreshManifest: (id: string) => request<PhysicalPrototype>(`/api/prototypes/${encodeURIComponent(id)}/refresh-manifest`, { method: 'POST' }),
  suggestMappings: (id: string) => request<{ prototype_id: string; mappings: PrototypeMapping[] }>(`/api/prototypes/${encodeURIComponent(id)}/suggest-mappings`, { method: 'POST' }),
  remove: (id: string) => request<{ ok: boolean }>(`/api/prototypes/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  run: (id: string, payload: { scenario?: Record<string, unknown>; inputs?: Record<string, unknown>; assertions?: Array<Record<string, unknown>>; adapter_override?: Record<string, unknown> }) =>
    request<PrototypeRun>(`/api/prototypes/${encodeURIComponent(id)}/runs`, { method: 'POST', body: JSON.stringify(payload) }),
  listRuns: (id: string) => request<{ runs: PrototypeRun[] }>(`/api/prototypes/${encodeURIComponent(id)}/runs`),
  completeRun: (id: string, runId: string, payload: { status: string; observations?: Record<string, unknown>; logs?: Array<Record<string, unknown>> }) =>
    request<PrototypeRun>(`/api/prototypes/${encodeURIComponent(id)}/runs/${encodeURIComponent(runId)}/complete`, { method: 'POST', body: JSON.stringify(payload) }),
}
