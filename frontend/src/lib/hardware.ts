import { apiHeaders, API_BASE_URL, apiUrl } from './api-base'

export type HardwarePin = { name: string; x?: number; y?: number }
export type HardwareComponent = {
  id: string; type: string; x: number; y: number; rotation: number; properties: Record<string, unknown>
}
export type WireEndpoint = { component: string; pin: string }
export type HardwareWire = { id: string; from: WireEndpoint; to: WireEndpoint; color: string }
export type Firmware = { filename: string; source: string; revision: number }
export type HardwareArtifact = {
  id: string; format: string; board: string; source_revision: number; project_revision: number; hex: string; url?: string
  config_fields_applied?: string[]; config_fingerprint?: string
}
export type CompilerResult = {
  status: string; source_revision?: number; project_revision?: number; stdout?: string; stderr?: string
  errors?: unknown[]; artifact?: HardwareArtifact | null; source?: string; auto_installed_libraries?: string[]
  libraries?: string[]; config_fields_applied?: string[]
}
export type FirmwareConfigField = {
  id: string
  name: string
  label: string
  kind: 'wifi-ssid' | 'wifi-password' | 'secret' | 'url' | 'identity' | 'location' | 'text'
  sensitive: boolean
  configured: boolean
  current_value: string
  line: number
  declaration: string
  hint: string
}

export type FirmwareConfigScan = { fields: FirmwareConfigField[]; count: number }
export type FirmwareConfigInstructions = { field_id: string; instructions: string; source: 'opencode' | 'fallback' }

export type HardwareProject = {
  id: string; schema_version: number; revision: number; name: string; board: string
  components: HardwareComponent[]; wires: HardwareWire[]; firmware: Firmware; libraries?: string[]
  software?: { enabled?: boolean; hosted_slug?: string | null; title?: string; baud_rate?: number } | null
  history: { revision: number; operation: string }[]; compiler: CompilerResult | null
  runtime_token: string; created_at: string; updated_at: string
}
export type HardwareProjectSummary = Pick<HardwareProject, 'id' | 'name' | 'board' | 'revision' | 'created_at' | 'updated_at'>
export type CatalogComponent = {
  id?: string; type?: string; name: string; category?: string; description?: string; thumbnail?: string; tagName?: string
  pins?: (string | HardwarePin)[]; connectable?: boolean; simulation_supported?: boolean; simulation_boards?: string[]; simulation_scope?: string; spice_model?: string
  properties?: unknown; defaultValues?: Record<string, unknown>; supported_board?: boolean; schematic_only?: boolean; compile?: boolean; compile_timeout_seconds?: number; simulation?: string; unavailable_reason?: string; wireup?: boolean
}
export type HardwareCommand =
  | 'read_project' | 'search_components' | 'add_component' | 'remove_component' | 'modify_component'
  | 'connect_wire' | 'remove_wire' | 'generate_firmware' | 'read_firmware' | 'edit_firmware' | 'set_libraries'
  | 'compile_firmware' | 'run_simulation' | 'stop_simulation' | 'read_simulation_results'
  | 'read_compiler_errors' | 'calculator' | 'undo'

export class HardwareApiError extends Error {
  status: number
  constructor(message: string, status: number) {
    super(message)
    this.name = 'HardwareApiError'
    this.status = status
  }
}

export type HardwareRequestOptions = { signal?: AbortSignal; compileTimeoutSeconds?: number }

export function createRequestSignal(timeoutMs: number, signal?: AbortSignal | null) {
  const controller = new AbortController()
  let timedOut = false
  const abort = () => controller.abort(signal?.reason)
  if (signal?.aborted) abort()
  else signal?.addEventListener('abort', abort, { once: true })
  const timer = setTimeout(() => {
    if (controller.signal.aborted) return
    timedOut = true
    controller.abort(new DOMException('Hardware request timed out.', 'TimeoutError'))
  }, timeoutMs)
  return {
    signal: controller.signal,
    get timedOut() { return timedOut },
    dispose: () => { clearTimeout(timer); signal?.removeEventListener('abort', abort) },
  }
}

export function hardwareCommandTimeoutMs(board: string | undefined, name: HardwareCommand, compileTimeoutSeconds?: number): number {
  if (name === 'run_simulation' && board?.startsWith('esp32-')) return 100_000
  if (name !== 'compile_firmware') return 15_000
  const boardTimeout = board?.startsWith('esp32') || board?.startsWith('xiao-esp32') ? 600
    : board === 'pi-pico' || board === 'pi-pico-w' ? 300 : 90
  const seconds = typeof compileTimeoutSeconds === 'number' && Number.isFinite(compileTimeoutSeconds) && compileTimeoutSeconds > 0 ? compileTimeoutSeconds : boardTimeout
  // Allow both free Render services to wake up, plus the compile/admission budget.
  return Math.min(seconds + 180, 780) * 1000
}

async function request<T>(path: string, init?: RequestInit, timeoutMs = 15_000, operation = 'Hardware request'): Promise<T> {
  const deadline = createRequestSignal(timeoutMs, init?.signal)
  try {
    const response = await fetch(apiUrl(`/api/hardware${path}`), {
      ...init, signal: deadline.signal, headers: { ...apiHeaders({ 'Content-Type': 'application/json' }), ...init?.headers },
    })
    const body = await response.json().catch(() => null)
    deadline.signal.throwIfAborted()
    if (!response.ok) {
      const detail = typeof body?.detail === 'string' ? body.detail : `Hardware request failed (${response.status}).`
      throw new HardwareApiError(detail, response.status)
    }
    if (body === null) throw new HardwareApiError('Hardware server returned an invalid response.', response.status)
    return body as T
  } catch (error) {
    if (deadline.timedOut) throw new HardwareApiError(`${operation} timed out after ${timeoutMs / 1000} seconds. Check the hardware service and retry. The server operation may still be in progress.`, 408)
    if (deadline.signal.aborted) throw deadline.signal.reason
    if (error instanceof HardwareApiError) throw error
    throw new HardwareApiError('Unable to reach the hardware service. Check your connection and retry.', 0)
  } finally { deadline.dispose() }
}

export type ProjectFileListing = { project: string; files: string[] }
export type ProjectFileWriteResult = { ok: boolean; bytes: number; project: HardwareProject }

function projectFilePath(path: string): string {
  return path.split('/').map(encodeURIComponent).join('/')
}

/** Project files are UTF-8 text, so they cannot go through the JSON request helper. */
async function projectFileText(path: string, operation = 'Project file request', signal?: AbortSignal): Promise<string> {
  const deadline = createRequestSignal(15_000, signal)
  try {
    const response = await fetch(apiUrl(`/api/hardware${path}`), {
      headers: apiHeaders({ 'Content-Type': 'text/plain; charset=utf-8' }), signal: deadline.signal,
    })
    const text = await response.text()
    deadline.signal.throwIfAborted()
    if (!response.ok) {
      let detail = text
      try { detail = JSON.parse(text)?.detail || text } catch { /* plain-text error */ }
      throw new HardwareApiError(String(detail).slice(0, 800), response.status)
    }
    return text
  } catch (error) {
    if (deadline.timedOut) throw new HardwareApiError(`${operation} timed out. Retry shortly.`, 408)
    if (deadline.signal.aborted) throw deadline.signal.reason
    if (error instanceof HardwareApiError) throw error
    throw new HardwareApiError('Unable to reach the hardware service.', 0)
  } finally { deadline.dispose() }
}

export type PreflightFinding = {
  code: string
  severity: 'error' | 'warning' | 'info'
  component?: string
  title: string
  detail: string
  fix: string
}

export type RailBudget = {
  rail: string
  typical_ma: number
  peak_ma: number
  limit_ma: number
  utilization_pct: number
  status: 'ok' | 'caution' | 'overload'
}

export type PreflightReport = {
  project_id: string
  revision: number
  board: string | null
  board_profile: {
    name: string
    logic_v: number
    five_volt_tolerant: boolean
    gpio_max_ma: number
    rails: Record<string, number>
  } | null
  verdict: 'pass' | 'caution' | 'fail'
  summary: {
    errors: number
    warnings: number
    nets: number
    components: number
    wires: number
    gpio_peak_ma: number
  }
  rails: RailBudget[]
  findings: PreflightFinding[]
}

export type BomItem = {
  part: string
  type: string
  value: string
  quantity: number
  designators: string[]
  component_ids: string[]
}

export type BomReport = {
  project_id: string
  name: string
  revision: number
  board: string | null
  verdict: 'pass' | 'caution' | 'fail'
  items: BomItem[]
  total_parts: number
  wiring: { step: number; from: string; to: string; color: string }[]
  checklist: string[]
  csv: string
  markdown: string
}

export const hardwareApi = {
  listProjects: (options: HardwareRequestOptions = {}) => request<{ projects: HardwareProjectSummary[] }>('/projects', { signal: options.signal }),
  createProject: (name: string, options: HardwareRequestOptions = {}) => request<HardwareProject>('/projects', {
    method: 'POST', body: JSON.stringify({ name, board: 'unselected' }), signal: options.signal,
  }),
  deleteProject: (id: string, options: HardwareRequestOptions = {}) => request<{ deleted: string }>(`/projects/${encodeURIComponent(id)}`, { method: 'DELETE', signal: options.signal }),
  getProject: (id: string, options: HardwareRequestOptions = {}) => request<HardwareProject>(`/projects/${encodeURIComponent(id)}`, { signal: options.signal }, 15_000, 'Project read'),
  preflight: (id: string, options: HardwareRequestOptions = {}) => request<PreflightReport>(`/projects/${encodeURIComponent(id)}/preflight`, { signal: options.signal }, 15_000, 'Pre-flight DRC'),
  bom: (id: string, options: HardwareRequestOptions = {}) => request<BomReport>(`/projects/${encodeURIComponent(id)}/bom`, { signal: options.signal }, 15_000, 'BOM export'),
  catalog: (query = '', limit = 200, options: HardwareRequestOptions = {}) => request<{ components: CatalogComponent[]; boards: CatalogComponent[] }>(
    `/catalog?q=${encodeURIComponent(query)}&limit=${limit}`, { signal: options.signal },
  ),
  command: <T = HardwareProject>(project: Pick<HardwareProject, 'id' | 'runtime_token'> & Partial<Pick<HardwareProject, 'board'>>, name: HardwareCommand, args: Record<string, unknown> = {}, options: HardwareRequestOptions = {}) =>
    request<T>(`/project/${encodeURIComponent(project.id)}/command`, {
      method: 'POST', body: JSON.stringify({ name, args, runtime_token: project.runtime_token }), signal: options.signal,
    }, hardwareCommandTimeoutMs(project.board, name, options.compileTimeoutSeconds), `Hardware ${name.replaceAll('_', ' ')}`),
  listProjectFiles: (projectId: string, options: HardwareRequestOptions = {}) =>
    request<ProjectFileListing>(`/project/${encodeURIComponent(projectId)}/files`, { signal: options.signal }, 15_000, 'Project file list'),
  readProjectFile: (projectId: string, path: string, options: HardwareRequestOptions = {}) =>
    projectFileText(`/project/${encodeURIComponent(projectId)}/files/${projectFilePath(path)}`, 'Project file read', options.signal),
  writeProjectFile: (projectId: string, path: string, content: string, expectedRevision?: number, setFirmware = false, options: HardwareRequestOptions = {}) =>
    request<ProjectFileWriteResult>(`/project/${encodeURIComponent(projectId)}/files/${projectFilePath(path)}`, {
      method: 'PUT', body: JSON.stringify({ content, expected_revision: expectedRevision, set_firmware: setFirmware }), signal: options.signal,
    }, 15_000, 'Project file save'),
  deleteProjectFile: (projectId: string, path: string, options: HardwareRequestOptions = {}) =>
    request<{ ok: boolean; project: HardwareProject }>(`/project/${encodeURIComponent(projectId)}/files/${projectFilePath(path)}`, {
      method: 'DELETE', signal: options.signal,
    }, 15_000, 'Project file delete'),
  scanFirmwareConfig: (projectId: string, options: HardwareRequestOptions = {}) =>
    request<FirmwareConfigScan>(`/project/${encodeURIComponent(projectId)}/firmware-config/scan`, {
      method: 'POST', body: '{}', signal: options.signal,
    }, 15_000, 'Firmware config scan'),
  firmwareConfigInstructions: (projectId: string, fieldId: string, options: HardwareRequestOptions = {}) =>
    request<FirmwareConfigInstructions>(`/project/${encodeURIComponent(projectId)}/firmware-config/instructions`, {
      method: 'POST', body: JSON.stringify({ field_id: fieldId }), signal: options.signal,
    }, 150_000, 'AI instructions'),
}

export type BrowserDiagnosticsReport = {
  runtime_token: string
  summary: Record<string, string | number | boolean | null>
  events: { at: number; level: string; code: string; detail?: string }[]
}

/**
 * Report a browser runtime's own event log. Deliberately fire-and-forget: diagnostics must
 * never make a working workspace fail, and the call is short so it cannot stall a close.
 */
export async function reportBrowserDiagnostics(
  project: Pick<HardwareProject, 'id' | 'runtime_token'>, report: Omit<BrowserDiagnosticsReport, 'runtime_token'>,
): Promise<void> {
  try {
    await request<{ accepted: number }>(`/project/${encodeURIComponent(project.id)}/diagnostics`, {
      method: 'POST', body: JSON.stringify({ ...report, runtime_token: project.runtime_token }),
    }, 8_000, 'Runtime diagnostics')
  } catch { /* Diagnostics are best effort; the run itself is unaffected. */ }
}

export function catalogType(component: CatalogComponent): string {
  return component.type ?? component.id ?? ''
}

export function catalogPins(component?: CatalogComponent): string[] {
  if (component?.connectable === false) return []
  return (component?.pins ?? []).map(pin => typeof pin === 'string' ? pin : pin.name).filter(Boolean)
}

export function isHardwareProject(value: unknown): value is HardwareProject {
  return !!value && typeof value === 'object' && 'id' in value && 'components' in value && 'firmware' in value && 'revision' in value
}

export function artifactIsCurrent(project: HardwareProject): boolean {
  const artifact = project.compiler?.artifact
  return (project.compiler?.status === 'simulation_ready' || project.compiler?.status === 'compilation_complete') && !!artifact &&
    artifact.source_revision === project.firmware.revision && artifact.board === project.board
}

export function runtimeUrl(project: Pick<HardwareProject, 'id' | 'runtime_token'>): string {
  const url = new URL(`/api/hardware/project/${encodeURIComponent(project.id)}/runtime`, API_BASE_URL || window.location.href)
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
  url.searchParams.set('token', project.runtime_token)
  return url.toString()
}
