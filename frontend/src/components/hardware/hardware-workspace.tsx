import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { CSSProperties, PointerEvent as ReactPointerEvent, ReactNode, WheelEvent as ReactWheelEvent } from 'react'
import { Link, useParams } from 'react-router-dom'
import { Bot, Box, Activity, Grid3x3, Hand, Wifi, Copy, RotateCw, Cable, ArrowLeft, Check, ChevronDown, ChevronRight, CircuitBoard, Code2, Cpu, FlaskConical, FolderOpen, Globe, LoaderCircle, Maximize, Minus, Moon, Play, Plus, RefreshCw, Save, Search, Sliders, Square, Sun, Terminal, Trash2, Undo2, Waves, Wrench, X, Zap } from 'lucide-react'
import { ComponentRegistry } from '../../../../vendor/velxio/frontend/src/services/ComponentRegistry'
import { artifactIsCurrent, catalogPins, catalogType, hardwareApi, HardwareApiError, isHardwareProject } from '../../lib/hardware'
import { closeAllBackgroundTerminals, startBackgroundTerminal } from '../../lib/background-terminal'
import type { CatalogComponent, CompilerResult, Firmware, FirmwareConfigField, HardwareCommand, HardwareComponent, HardwarePin, HardwareProject, WireEndpoint } from '../../lib/hardware'
import { connectedEndpoints, HardwareRuntime } from '../../hardware/runtime'
import type { RuntimeResults } from '../../hardware/runtime'
import { ESP_BOARDS } from '../../hardware/espEmulator'
import { getEspNetwork, setEspNetwork } from '../../hardware/espNetwork'
import type { EspWifiAuth } from '../../hardware/espNetwork'
import { ensureEspBridgeRelay } from '../../hardware/espNetworkBridge'
import { readEspFirmwareWifi } from '../../hardware/espFirmwareWifi'
import { HardwarePart } from '../../hardware/part'
import { roundedWirePath } from '../../hardware/wire-path'
import './hardware-workspace.css'
import './hardware-theme.css'
import { useTheme } from '../../lib/theme'
import { WorkspaceLoading } from '../ui/workspace-loading'
import { BoardFlashDialog } from '../ui/board-flash-dialog'
import { visibleForBuilding } from '../../lib/simulation-catalog'
import { EspNetworkDialog } from '../ui/esp-network-dialog'
import { FirmwareConfigDialog } from '../ui/firmware-config-dialog'
import { PhysicsPrototypePanel } from './physics-prototype-panel'
import { SensorControlPanel } from './sensor-control-panel'
import { SerialPlotter } from './serial-plotter'
import { SimpleTerminal } from './simple-terminal'
import { AgentDock } from './agent-dock'
import { formatBoundKeyLabel, getComponentInputDef, hasComponentInputs, normalizeBoundKey } from '../../lib/component-inputs'
import { computeWorldSize, endpointKey, snapCoordinate, traceHighlightedNet, zoomAroundPoint } from '../../lib/canvas-netlist'

type WorkspaceTab = 'circuit' | 'parts' | 'files'
type DockTab = 'compiler' | 'serial' | 'plotter' | 'results' | 'tools' | 'terminal' | 'agent'
export type HardwareWorkspaceView = 'circuit' | 'schematic' | 'bench3d' | 'prototype'
export type ProjectSurface = 'hardware' | 'software'
export type HardwareWorkspaceProps = {  fileListSlot?: ReactNode; fileViewerSlot?: ReactNode; filePanelHeaderSlot?: ReactNode
  compileSource?: { path: string; source: string } | null
  viewerDirty?: boolean
  onPersistCompileSource?: (path: string, source: string) => Promise<void>
  onProjectChange?: (project: HardwareProject | null) => void
  schematicSlot?: ReactNode; bench3dSlot?: ReactNode; oscilloscopeSlot?: ReactNode; analysisSlot?: ReactNode
  onRuntimeChange?: (runtime: HardwareRuntime | null) => void
  onResultsChange?: (results: RuntimeResults | null) => void
  view?: HardwareWorkspaceView; onViewChange?: (view: HardwareWorkspaceView) => void
  embedded?: boolean
  activeSurface?: ProjectSurface
  onSurfaceChange?: (surface: ProjectSurface) => void
  softwareToggleVisible?: boolean
  initialPrompt?: string
  renderSoftwareSurface?: (ctx: {
    project: HardwareProject | null
    runtime: HardwareRuntime | null
    results: RuntimeResults | null
    visible: boolean
  }) => ReactNode
}

type RemoteSimulationSnapshot = { 
  status?: string; 
  session_id?: string; 
  serial?: string; 
  gpio?: Array<{pin: number; state: number}>
}

function isRemoteSimulationBoard(board?: string | null): boolean {
  return board === 'esp32-devkit-v1' || board === 'esp32-devkit-c-v4'
}

// Runtime statuses come from HardwareRuntime.handleClose(). Most drops are the
// backend restarting, sleeping or losing its network — not a second tab — so the
// notice must say what actually happened and whether a retry can help.
function browserRuntimeNotice(connection: string): string {
  if (connection.startsWith('Reconnecting')) return 'Browser runtime lost its connection to the backend (it restarted, redeployed or slept). Reconnecting automatically; the simulation resumes when the link is back.'
  if (connection === 'Owned by another browser' || connection === 'Replaced') return 'Another tab or browser owns this project runtime. Close it, then press Reconnect.'
  if (connection === 'Project missing on server') return 'The backend no longer has this project: its disk is ephemeral, so a restart or redeploy erased it. Open a project that still exists, or give the service a persistent disk.'
  if (connection === 'Runtime authorization failed') return 'The backend rejected this project runtime token. Reload the project to fetch a current token.'
  if (connection === 'Connection failed') return 'The backend is unreachable (cold start, deploy or wrong API URL). Retrying automatically; press Reconnect after the service is live.'
  return `Browser runtime: ${connection}. Press Reconnect to retry.`
}

function remoteRuntimeResults(value: unknown, board: string): RuntimeResults {
  const snapshot = value && typeof value === 'object' ? value as RemoteSimulationSnapshot : {}
  const state = snapshot.status ?? 'unknown'
  
  // Extract GPIO state from remote snapshot
  const pins: RuntimeResults['pins'] = {}
  const gpio = Array.isArray(snapshot.gpio) ? snapshot.gpio : []
  
  // Build pin state map from GPIO events (latest state wins)
  const pinStates = new Map<number, boolean>()
  for (const event of gpio) {
    if (typeof event.pin === 'number' && typeof event.state === 'number') {
      pinStates.set(event.pin, event.state !== 0)
    }
  }
  
  // Populate pins object with GPIO states
  for (const [pin, level] of pinStates) {
    pins[`GPIO${pin}`] = { level, drive: 'mcu' }
  }
  
  return {
    running: state === 'running', engine: 'remote-qemu', artifact_id: null, cycles: 0, simulated_ms: 0,
    serial: typeof snapshot.serial === 'string' ? snapshot.serial : '', serial_link: null, pins,
    limitations: ['Remote QEMU GPIO polling captures output pin states every 150ms via monitor interface; timing is coarse compared to browser emulation but sufficient for visual feedback.'],
    board, state,
  }
}

const categoryNames: Record<string, string> = {
  boards: 'Microcontrollers', sensors: 'Sensors', displays: 'Displays', input: 'Inputs', output: 'Outputs',
  passive: 'Passives', analog: 'Analog', motors: 'Motors', communication: 'Communication', logic: 'Logic', other: 'Other components',
}
const categoryOrder = ['boards', 'input', 'output', 'sensors', 'displays', 'passive', 'analog', 'motors', 'communication', 'logic', 'other']

type WorkspaceLayout = {
  sidebar: number; sidebarOpen: boolean
  catalogSplit: number; viewer: number; filesOpen: boolean
  dock: number
}
const layoutKey = 'wireup.workspace.layout.v4'
const defaultLayout: WorkspaceLayout = {
  sidebar: 232, sidebarOpen: true,
  catalogSplit: Math.max(260, Math.round(window.innerHeight * .62)),
  viewer: 340,
  filesOpen: true,
  dock: 216,
}
const clamp = (value: number, min: number, max: number) => Math.min(max, Math.max(min, value))
const readLayout = (): WorkspaceLayout => {
  try {
    const saved = JSON.parse(localStorage.getItem(layoutKey) || localStorage.getItem('wireup.workspace.layout.v3') || '') as Partial<WorkspaceLayout>
    return {
      sidebar: clamp(Number(saved.sidebar) || defaultLayout.sidebar, 180, 480),
      sidebarOpen: saved.sidebarOpen !== false,
      catalogSplit: clamp(Number(saved.catalogSplit) || defaultLayout.catalogSplit, 200, Math.max(280, window.innerHeight - 180)),
      viewer: clamp(Number(saved.viewer) || defaultLayout.viewer, 0, 680),
      filesOpen: saved.filesOpen !== false,
      dock: clamp(Number(saved.dock) || defaultLayout.dock, 96, 480),
    }
  } catch { return defaultLayout }
}

const generatedPreviews = new Set(Object.keys(import.meta.glob('/public/component-previews/*.png')).map(path => path.split('/').pop()!.replace('.png', '')))

const CatalogThumbnail = memo(function CatalogThumbnail({ type, name, thumbnail }: { type: string; name: string; thumbnail?: string }) {
  const host = useRef<HTMLSpanElement>(null)
  const preview = thumbnail?.trim().startsWith('<svg') ? `data:image/svg+xml;charset=utf-8,${encodeURIComponent(thumbnail)}` : thumbnail || (generatedPreviews.has(type) ? `/component-previews/${type}.png` : `/component-svgs/${type}.svg`)
  const [imageFailed, setImageFailed] = useState(false)
  useEffect(() => {
    if (!imageFailed) return
    let active = true
    let cleanup: (() => void) | undefined
    const container = host.current
    void ComponentRegistry.getInstance().load().then(() => {
      const metadata = ComponentRegistry.getInstance().getById(type)
      if (!active || !host.current || !metadata || !customElements.get(metadata.tagName)) return
      const element = document.createElement(metadata.tagName)
      Object.assign(element, metadata.defaultValues)
      host.current.replaceChildren(element)
      const fit = () => {
        if (!active || !host.current) return
        const scale = Math.min(1, 65 / Math.max(element.offsetWidth, 1), 49 / Math.max(element.offsetHeight, 1))
        element.style.transform = `translate(-50%, -50%) scale(${scale})`
      }
      requestAnimationFrame(fit)
      const observer = new ResizeObserver(fit)
      observer.observe(element)
      cleanup = () => observer.disconnect()
    }).catch(() => {})
    return () => { active = false; cleanup?.(); container?.replaceChildren() }
  }, [imageFailed, type])
  return <span className="hw-catalog-art" aria-hidden="true">{!imageFailed ? <img src={preview} alt="" loading="lazy" onError={() => setImageFailed(true)} /> : <span ref={host} className="hw-catalog-element"><Cpu size={22} /></span>}<span className="hw-thumbnail-name">{name}</span></span>
})

export function HardwareWorkspace({ fileListSlot, fileViewerSlot, filePanelHeaderSlot, compileSource, viewerDirty = false, onPersistCompileSource, onProjectChange, schematicSlot, bench3dSlot, oscilloscopeSlot, analysisSlot, onRuntimeChange, onResultsChange, view, onViewChange, embedded = false, activeSurface = 'hardware', onSurfaceChange, softwareToggleVisible = false, initialPrompt, renderSoftwareSurface }: HardwareWorkspaceProps) {
  const { projectId } = useParams<{ projectId: string }>()
  const [loadAttempt, setLoadAttempt] = useState(0)
  const [loadError, setLoadError] = useState('')
  const [project, setProject] = useState<HardwareProject | null>(null)
  const projectRef = useRef<HardwareProject | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState('')
  const [notice, setNotice] = useState('')
  const [source, setSource] = useState('')
  const sourceRef = useRef('')
  const savedSource = useRef('')
  const draftRevision = useRef<number | null>(null)
  const [catalog, setCatalog] = useState<CatalogComponent[]>([])
  const [knownCatalog, setKnownCatalog] = useState<CatalogComponent[]>([])
  const catalogFor = useCallback((part: HardwareComponent) => knownCatalog.find(item => catalogType(item) === part.type), [knownCatalog])
  const [query, setQuery] = useState('')
  const [selected, setSelected] = useState('')
  const [tab, setTab] = useState<WorkspaceTab>('circuit')
  const [dock, setDock] = useState<DockTab>('compiler')
  const [consoleOpen, setConsoleOpen] = useState(false)
  const [terminalSessionId, setTerminalSessionId] = useState<string | null>(null)
  const autoOpenedPromptRef = useRef<string | null>(null)
  const [sketchOpen, setSketchOpen] = useState(false)
  const [scopeOpen, setScopeOpen] = useState(false)
  const [localView, setLocalView] = useState<HardwareWorkspaceView>('circuit')
  const activeView = view ?? localView
  const canvasViewport = useRef<HTMLDivElement>(null)
  const sketchDialog = useRef<HTMLDialogElement>(null)
  const scopeDialog = useRef<HTMLDialogElement>(null)
  const [connection, setConnection] = useState('Disconnected')
  const [dismissedGap, setDismissedGap] = useState(0)
  const [flashOpen, setFlashOpen] = useState(false)
  const [networkOpen, setNetworkOpen] = useState(false)
  const [configOpen, setConfigOpen] = useState(false)
  const [configMode, setConfigMode] = useState<'compile' | 'run'>('compile')
  const [configFields, setConfigFields] = useState<FirmwareConfigField[]>([])
  const configFieldsRef = useRef<FirmwareConfigField[]>([])
  const [wireDetails, setWireDetails] = useState<{ id: string; x: number; y: number } | null>(null)
  const [simMode, setSimMode] = useState(false)
  const [activeInputPartId, setActiveInputPartId] = useState<string | null>(null)
  const [inputResetNonce, setInputResetNonce] = useState(0)
  const [sessionKeyBindings, setSessionKeyBindings] = useState<Record<string, string>>({})
  const [runtime, setRuntime] = useState<HardwareRuntime | null>(null)
  const runtimeRef = useRef<HardwareRuntime | null>(null)
  runtimeRef.current = runtime
  useEffect(() => { onRuntimeChange?.(runtime); return () => onRuntimeChange?.(null) }, [runtime, onRuntimeChange])
  const [results, setResults] = useState<RuntimeResults | null>(null)
  useEffect(() => { onResultsChange?.(results) }, [results, onResultsChange])
  // Start opencode in a real PTY while the workspace splash is still visible.
  // The session stays alive after the Terminal tab is closed.
  useEffect(() => {
    if (!loading || !projectId) return
    // Always apply the session id when it resolves, even if a later refresh
    // re-ran this effect while OpenCode was starting.
    void startBackgroundTerminal(projectId, initialPrompt).then(setTerminalSessionId).catch(() => {})
  }, [loading, projectId, initialPrompt])
  // A landing-page prompt should land in an already-open terminal so the user
  // can immediately watch (and resize/drag) the agent session.
  useEffect(() => {
    if (!loading || !projectId) return
    const prompt = initialPrompt?.trim()
    if (!prompt || autoOpenedPromptRef.current === prompt) return
    autoOpenedPromptRef.current = prompt
    setDock('terminal')
    setConsoleOpen(true)
  }, [loading, projectId, initialPrompt])
  useEffect(() => {
    const closeOnUnload = () => closeAllBackgroundTerminals()
    window.addEventListener('beforeunload', closeOnUnload)
    return () => window.removeEventListener('beforeunload', closeOnUnload)
  }, [])
  const prevRunningRef = useRef(false)
  useEffect(() => {
    const running = Boolean(results?.running)
    if (running && !prevRunningRef.current) setInputResetNonce(value => value + 1)
    prevRunningRef.current = running
  }, [results?.running])
  const [compiler, setCompiler] = useState<CompilerResult | null>(null)
  const [pins, setPins] = useState<Record<string, HardwarePin[]>>({})
  const [wireStart, setWireStart] = useState<WireEndpoint | null>(null)
  const [from, setFrom] = useState('')
  const [to, setTo] = useState('')
  const [wireColor, setWireColor] = useState('#a3e635')
  const { theme, toggleTheme } = useTheme()
  const [serialInput, setSerialInput] = useState('')
  const [expression, setExpression] = useState('')
  const [toolOutput, setToolOutput] = useState('')
  const [properties, setProperties] = useState('{}')
  const [position, setPosition] = useState({ x: 0, y: 0, rotation: 0 })
  const [zoom, setZoom] = useState(1)
  const [snapToGrid, setSnapToGrid] = useState(true)
  const [panMode, setPanMode] = useState(false)
  const [isPanning, setIsPanning] = useState(false)
  const [spaceHeld, setSpaceHeld] = useState(false)
  const spaceHeldRef = useRef(false)
  const [cursorWorld, setCursorWorld] = useState<{ x: number; y: number } | null>(null)
  const cursorFrame = useRef<number | null>(null)
  const cursorPoint = useRef<{ x: number; y: number } | null>(null)
  const [hoveredPin, setHoveredPin] = useState<WireEndpoint | null>(null)
  const [hoveredWireId, setHoveredWireId] = useState<string | null>(null)
  const [dragPreview, setDragPreview] = useState<{ id: string; x: number; y: number } | null>(null)
  const dragCleanup = useRef<(() => void) | null>(null)
  const panCleanup = useRef<(() => void) | null>(null)
  useEffect(() => () => {
    dragCleanup.current?.(); panCleanup.current?.()
    if (cursorFrame.current !== null) cancelAnimationFrame(cursorFrame.current)
  }, [projectId])
  const [session, setSession] = useState(0)
  const [layout, setLayout] = useState<WorkspaceLayout>(readLayout)
  const [resizing, setResizing] = useState<'sidebar' | 'viewer' | 'catalogSplit' | 'dock' | null>(null)
  useEffect(() => { try { localStorage.setItem(layoutKey, JSON.stringify(layout)) } catch { /* Layout resets if storage is unavailable. */ } }, [layout])
  // A saved split must not squeeze either panel away when the window shrinks.
  useEffect(() => {
    const fit = () => setLayout(previous => {
      const viewer = clamp(previous.viewer, 0, Math.max(0, Math.min(680, window.innerWidth - 320)))
      return {
        ...previous,
        viewer,
        sidebar: clamp(previous.sidebar, 0, Math.max(0, Math.min(480, window.innerWidth - viewer - 320))),
        catalogSplit: clamp(previous.catalogSplit, 200, Math.max(280, window.innerHeight - 180)),
      }
    })
    window.addEventListener('resize', fit)
    return () => window.removeEventListener('resize', fit)
  }, [])
  const busyRef = useRef(false)

  // Drag any divider freely. No snapping or auto-close: close buttons decide.
  const startResize = (kind: 'sidebar' | 'viewer' | 'catalogSplit' | 'dock') => (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return
    event.preventDefault()
    const horizontal = kind === 'sidebar' || kind === 'viewer'
    const origin = horizontal ? event.clientX : event.clientY
    const start = layout[kind]
    const wasOpen = kind === 'sidebar' ? layout.sidebarOpen : kind === 'viewer' ? layout.filesOpen : true
    setResizing(kind)
    document.body.classList.add('hw-resizing', horizontal ? 'hw-resizing-col' : 'hw-resizing-row')
    const move = (moveEvent: PointerEvent) => {
      const delta = horizontal ? moveEvent.clientX - origin : moveEvent.clientY - origin
      setLayout(previous => {
        if (kind === 'sidebar') {
          const max = Math.max(0, Math.min(480, window.innerWidth - (previous.filesOpen ? previous.viewer : 0) - 320))
          return { ...previous, sidebar: clamp(wasOpen ? start + delta : delta, 0, max), sidebarOpen: wasOpen || delta > 0 }
        }
        if (kind === 'viewer') {
          const max = Math.max(0, Math.min(680, window.innerWidth - (previous.sidebarOpen ? previous.sidebar : 0) - 320))
          return { ...previous, viewer: clamp(wasOpen ? start - delta : -delta, 0, max), filesOpen: wasOpen || delta < 0 }
        }
        if (kind === 'catalogSplit') {
          return { ...previous, catalogSplit: clamp(start + delta, 200, Math.max(280, window.innerHeight - 180)) }
        }
        return { ...previous, dock: clamp(start - delta, 96, Math.max(120, Math.min(480, Math.round(window.innerHeight * .7)))) }
      })
    }
    const finish = () => {
      window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', finish); window.removeEventListener('pointercancel', finish)
      document.body.classList.remove('hw-resizing', 'hw-resizing-col', 'hw-resizing-row')
      setResizing(null)
    }
    window.addEventListener('pointermove', move); window.addEventListener('pointerup', finish); window.addEventListener('pointercancel', finish)
  }

  const acceptProject = useCallback((next: HardwareProject, forceSource = false) => {
    const previous = projectRef.current
    // The 5 s poll normally returns an identical project. Those cheap identity
    // fields are enough to detect that without stringifying the whole object.
    if (previous?.id === next.id && (
      previous.revision > next.revision ||
      (!forceSource && previous.revision === next.revision && previous.updated_at === next.updated_at && previous.runtime_token === next.runtime_token)
    )) return
    if (!next.runtime_token && previous?.id === next.id) next = { ...next, runtime_token: previous.runtime_token }
    runtimeRef.current?.updateProject(next)
    projectRef.current = next
    setProject(next)
    setCompiler(next.compiler)
    if (forceSource || !previous || previous.id !== next.id || sourceRef.current === savedSource.current) {
      sourceRef.current = next.firmware.source
      setSource(next.firmware.source)
      draftRevision.current = next.revision
    }
    savedSource.current = next.firmware.source
  }, [])

  useEffect(() => {
    let active = true
    const controller = new AbortController()
    const loadingStarted = performance.now()
    let finishTimer: ReturnType<typeof setTimeout> | undefined
    setLoading(true); setLoadError(''); setError(''); setProject(null); projectRef.current = null
    setSelected(''); setPins({}); setResults(null); setWireStart(null)
    if (!projectId) {
      setLoadError('No project was selected. Open a prototype from the home page.')
      setLoading(false)
      return
    }
    void hardwareApi.getProject(projectId, { signal: controller.signal }).then(value => {
      if (active) acceptProject(value, true)
    }).catch(error => { if (active) setLoadError(error.message) }).finally(() => {
      finishTimer = setTimeout(() => { if (active) setLoading(false) }, Math.max(0, 1400 - (performance.now() - loadingStarted)))
    })
    return () => { active = false; controller.abort(); clearTimeout(finishTimer) }
  }, [projectId, acceptProject, loadAttempt])

  useEffect(() => { onProjectChange?.(project) }, [project, onProjectChange])

  useEffect(() => {
    let active = true
    const controller = new AbortController()
    void hardwareApi.catalog('', 200, { signal: controller.signal }).then(async value => {
      const registry = ComponentRegistry.getInstance()
      await registry.load()
      for (const board of value.boards) {
        const id = catalogType(board)
        if (registry.getById(id) || !board.tagName) continue
        const alias = id === 'pi-pico' ? 'raspberry-pi-pico' : id === 'pi-pico-w' ? 'raspberry-pi-pico-w' : id
        const metadata = registry.getById(alias)
        if (metadata) registry.mergeComponents([{ ...metadata, id, tagName: board.tagName }])
      }
      if (active) setKnownCatalog([...value.components, ...value.boards])
    }).catch(error => { if (active) setError(error.message) })
    return () => { active = false; controller.abort() }
  }, [loadAttempt])

  useEffect(() => {
    let active = true
    const controller = new AbortController()
    const timer = setTimeout(() => {
      void hardwareApi.catalog(query, 200, { signal: controller.signal }).then(value => {
        if (active) setCatalog([...value.boards.map(board => ({...board,category:'boards'})), ...value.components].filter((part, index, all) => all.findIndex(other => catalogType(other) === catalogType(part)) === index).filter(part => !query.trim() || `${part.name} ${catalogType(part)}`.toLowerCase().includes(query.trim().toLowerCase())))
      }).catch(error => { if (active) setError(error.message) })
    }, 200)
    return () => { active = false; controller.abort(); clearTimeout(timer) }
  }, [query])

  useEffect(() => {
    const current = projectRef.current
    if (!current || current.id !== projectId) return
    if (isRemoteSimulationBoard(current.board)) {
      setConnection('Remote QEMU')
      setRuntime(null)
      return
    }
    const bridge = new HardwareRuntime(setResults)
    bridge.connect(current, setConnection, acceptProject)
    setRuntime(bridge)
    return () => { bridge.dispose(); setRuntime(null) }
  }, [project?.id, projectId, session, acceptProject])

  useEffect(() => {
    if (!projectId || projectRef.current?.id !== projectId) return
    let active = true
    let inFlight: AbortController | null = null
    const refresh = () => {
      if (!active || inFlight || busyRef.current || document.hidden) return
      const controller = new AbortController()
      inFlight = controller
      void hardwareApi.getProject(projectId, { signal: controller.signal }).then(next => { if (active) acceptProject(next) })
        .catch(error => { if (active && !controller.signal.aborted) setError(error instanceof Error ? error.message : 'Unable to refresh the project.') })
        .finally(() => { if (inFlight === controller) inFlight = null })
    }
    const timer = setInterval(refresh, 5000)
    window.addEventListener('focus', refresh)
    const agentRefresh = (event: Event) => { if ((event as CustomEvent<string>).detail === projectId) refresh() }
    window.addEventListener('wireup-project-updated', agentRefresh)
    return () => { active = false; inFlight?.abort(); clearInterval(timer); window.removeEventListener('focus', refresh); window.removeEventListener('wireup-project-updated', agentRefresh) }
  }, [projectId, project?.id, acceptProject])

  const perform = async (label: string, task: () => Promise<void>) => {
    if (busyRef.current) return
    busyRef.current = true; setBusy(label); setError(''); setNotice('')
    try { await task() } catch (error) {
      setError(error instanceof Error ? error.message : 'Hardware operation failed.')
      if (error instanceof HardwareApiError && error.status === 409 && projectRef.current) {
        try { acceptProject(await hardwareApi.getProject(projectRef.current.id)) } catch { /* Keep the original conflict visible. */ }
      }
    } finally { busyRef.current = false; setBusy('') }
  }
  const command = async (name: HardwareCommand, args: Record<string, unknown> = {}, mutation = false) => {
    const current = projectRef.current
    if (!current) throw new Error('Open a project first.')
    const value = await hardwareApi.command<unknown>(current, name, { ...args, ...(mutation ? { expected_revision: current.revision } : {}) }, {
      compileTimeoutSeconds: knownCatalog.find(item => catalogType(item) === current.board)?.compile_timeout_seconds,
    })
    if (isHardwareProject(value)) {
      acceptProject(value, name === 'undo')
      if (value.board !== current.board) setNotice(`Selected ${value.board}. ${knownCatalog.find(item => catalogType(item) === value.board)?.unavailable_reason || knownCatalog.find(item => catalogType(item) === value.board)?.description || 'Compile capabilities depend on the selected board; native simulation may require additional setup.'}`)
    }
    return value
  }
  useEffect(() => {
    const current = projectRef.current
    if (!current || !isRemoteSimulationBoard(current.board) || !results?.running) return
    let active = true
    let inFlight = false
    const poll = async () => {
      const latest = projectRef.current
      if (!active || inFlight || busyRef.current || !latest) return
      inFlight = true
      try {
        const snapshot = await hardwareApi.command<RemoteSimulationSnapshot>(latest, 'read_simulation_results')
        if (active) setResults(remoteRuntimeResults(snapshot, latest.board))
      } catch (error) {
        if (active) setError(error instanceof Error ? error.message : 'Unable to read remote simulation results.')
      } finally { inFlight = false }
    }
    const timer = setInterval(() => { void poll() }, 500)
    return () => { active = false; clearInterval(timer) }
  }, [project?.id, project?.board, results?.running])
  // Update LED elements when remote ESP32 GPIO state changes
  useEffect(() => {
    if (!project || !isRemoteSimulationBoard(project.board) || !results) return
    
    for (const part of project.components) {
      const element = document.querySelector(`[data-component-id="${part.id}"]`) as HTMLElement & { led?: boolean; value?: boolean; brightness?: number } | null
      if (!element) continue
      
      // Update ESP32 onboard LED (GPIO2)
      if (part.type === 'esp32-devkit-v1' || part.type === 'esp32-devkit-c-v4') {
        element.led = results.pins['GPIO2']?.level === true
      }
      
      // Update external LED components
      if (part.type === 'led') {
        // Find which GPIO pins the LED is connected to
        const anodeEndpoints = connectedEndpoints(project, { component: part.id, pin: 'A' })
        const cathodeEndpoints = connectedEndpoints(project, { component: part.id, pin: 'C' })
        
        let anodeHigh = false
        let cathodeLow = false
        
        // Check if anode is connected to a HIGH GPIO
        for (const endpoint of anodeEndpoints) {
          const comp = project.components.find(c => c.id === endpoint.component)
          if (comp?.type.startsWith('esp32-')) {
            // Extract GPIO number from pin name (e.g., "GPIO2" or "2")
            const match = endpoint.pin.match(/(?:GPIO)?(\d+)/)
            if (match) {
              const pinName = `GPIO${match[1]}`
              if (results.pins[pinName]?.level === true) anodeHigh = true
            }
          }
        }
        
        // Check if cathode is connected to LOW GPIO or GND
        for (const endpoint of cathodeEndpoints) {
          const comp = project.components.find(c => c.id === endpoint.component)
          if (comp?.type.startsWith('esp32-')) {
            const match = endpoint.pin.match(/(?:GPIO)?(\d+)/)
            if (match) {
              const pinName = `GPIO${match[1]}`
              if (results.pins[pinName]?.level === false) cathodeLow = true
            }
          }
          // Check if connected to ground
          if (endpoint.component === 'board' && endpoint.pin === 'GND') cathodeLow = true
        }
        
        const lit = anodeHigh && cathodeLow
        element.value = lit
        element.brightness = lit ? 1 : 0
      }
    }
  }, [project, results])
  /** One save path for toolbar, dialog, compile and run. Always succeeds or throws. */
  const saveFirmwareSource = async () => {
    if (compileSource) {
      if (!onPersistCompileSource) throw new Error('The open firmware file cannot be saved in this workspace.')
      await onPersistCompileSource(compileSource.path, compileSource.source)
      const current = projectRef.current
      if (current) acceptProject(await hardwareApi.getProject(current.id), true)
      return
    }
    const current = projectRef.current
    if (!current) throw new Error('Open a project first.')
    if (sourceRef.current !== current.firmware.source) {
      const next = await hardwareApi.command<HardwareProject>(current, 'edit_firmware', {
        source: sourceRef.current, expected_revision: draftRevision.current ?? current.revision,
      })
      acceptProject(next, true)
    }
  }
  /** Apply sketch WiFi credentials, including any values just submitted in the config prompt. */
  const applyFirmwareWifiToSimulator = (
    sourceText: string,
    configValues?: Record<string, string>,
    fields: FirmwareConfigField[] = configFieldsRef.current,
  ) => {
    if (!projectRef.current || !ESP_BOARDS.has(projectRef.current.board)) return
    const credentials = readEspFirmwareWifi(sourceText)
    let ssid = credentials?.ssid ?? ''
    let password = credentials?.password ?? ''
    let auth: EspWifiAuth = credentials?.auth ?? 'wpa2-psk'
    for (const field of fields) {
      const value = configValues?.[field.id]
      if (typeof value !== 'string') continue
      const name = field.name.toLowerCase()
      if (field.kind === 'wifi-ssid' || (name.includes('wifi') && name.includes('ssid'))) ssid = value
      if (field.kind === 'wifi-password' || (field.sensitive && name.includes('wifi'))) password = value
    }
    if (!ssid && !password) return
    try {
      const current = getEspNetwork(projectRef.current.id)
      setEspNetwork(projectRef.current.id, { ...current, ssid, password, auth })
    } catch (error) {
      setNotice(`Skipped invalid sketch WiFi settings: ${error instanceof Error ? error.message : String(error)}`)
    }
  }

  /** Compile with transient config values; nothing here writes them to the project. */
  const compileFirmware = async (configValues: Record<string, string> = {}) => {
    await saveFirmwareSource()
    const current = projectRef.current
    const compileArgs: Record<string, unknown> = {
      source_path: compileSource?.path ?? current?.firmware.filename ?? 'sketch.ino',
    }
    if (Object.keys(configValues).length) compileArgs.config_values = configValues
    const value = await command('compile_firmware', compileArgs, true) as CompilerResult
    setCompiler(value)
    setDock('compiler')
    setConsoleOpen(true)
    setSketchOpen(false)
    setTab('circuit')
    if (projectRef.current) {
      const refreshed = await hardwareApi.getProject(projectRef.current.id)
      acceptProject(refreshed)
      // A compile that the server will not serve back leaves Run disabled forever.
      if (value.status === 'simulation_ready' && !artifactIsCurrent(refreshed)) {
        setError(`The compile succeeded but the project still reads as stale (artifact r${refreshed.compiler?.artifact?.source_revision ?? 'none'} vs firmware r${refreshed.firmware.revision}), so Run stays disabled. Reload the project and compile again.`)
      }
    }
    setNotice(value.status === 'simulation_ready' ? 'Firmware compiled. Ready for browser simulation.' : 'Firmware compiled, but this board needs a native runtime to simulate. Review diagnostics below.')
  }

  const scanConfigFields = async () => {
    const current = projectRef.current
    if (!current) throw new Error('Open a project first.')
    const scan = await hardwareApi.scanFirmwareConfig(current.id)
    configFieldsRef.current = scan.fields
    setConfigFields(scan.fields)
    return scan.fields
  }

  const requestConfiguredCompile = async () => {
    await saveFirmwareSource()
    const fields = await scanConfigFields()
    if (!fields.length) {
      await compileFirmware({})
      return
    }
    setConfigMode('compile')
    setConfigOpen(true)
  }

  /** Save edits, auto-start the host bridge, and compile stale firmware for Run. */
  const prepareSimulation = async (configValues?: Record<string, string>): Promise<boolean> => {
    const current = projectRef.current
    if (!current) throw new Error('Open a project first.')
    const sourceText = compileSource?.source || current.firmware.source
    applyFirmwareWifiToSimulator(sourceText, configValues)
    if (ESP_BOARDS.has(current.board)) {
      const bridge = await ensureEspBridgeRelay(current.id)
      if (bridge.relay !== 'online') {
        setNotice(`Running with local-only WiFi: ${bridge.message || 'the host bridge is unavailable.'}`)
      }
    }
    await saveFirmwareSource()
    const latest = projectRef.current
    if (!latest || !artifactIsCurrent(latest)) {
      if (!configValues) {
        const fields = await scanConfigFields()
        if (fields.length) {
          setConfigMode('run')
          setConfigOpen(true)
          return false
        }
      }
      await compileFirmware(configValues ?? {})
      if (projectRef.current) acceptProject(await hardwareApi.getProject(projectRef.current.id), true)
    }
    return true
  }

  const startSimulation = async (configValues?: Record<string, string>) => {
    if (!await prepareSimulation(configValues)) return
    const value = await command('run_simulation')
    if (remoteSimulation && projectRef.current) setResults(remoteRuntimeResults(value, projectRef.current.board))
    setDock('results')
    setConsoleOpen(true)
  }

  const submitConfiguredCompile = async (values: Record<string, string>) => {
    const mode = configMode
    setConfigOpen(false)
    if (mode === 'run') await perform('Starting simulation', () => startSimulation(values))
    else await perform('Compiling firmware', () => compileFirmware(values))
  }

  const dirty = viewerDirty || (!!project && !compileSource && source !== project.firmware.source)
  const canvasLocked = Boolean(simMode || results?.running)
  const mutationDisabled = !!busy || canvasLocked || dirty
  const selectedPart = project?.components.find(part => part.id === selected)
  const selectedElement = useRef<HTMLDivElement | null>(null)
  const [selectedSize, setSelectedSize] = useState({ width: 0, height: 0 })
  useEffect(() => {
    const element = selectedElement.current
    if (!element) return
    const measure = () => setSelectedSize({ width: element.offsetWidth, height: element.offsetHeight })
    const observer = new ResizeObserver(measure)
    observer.observe(element)
    measure()
    return () => observer.disconnect()
  }, [selectedPart?.id, selectedPart?.type, loading, activeView])
  useEffect(() => {
    if (!selectedPart) return
    setProperties(JSON.stringify(selectedPart.properties, null, 2))
    setPosition({ x: selectedPart.x, y: selectedPart.y, rotation: selectedPart.rotation })
  }, [selectedPart])

  const pinsChanged = useCallback((id: string, info: HardwarePin[]) => {
    setPins(previous => JSON.stringify(previous[id]) === JSON.stringify(info) ? previous : { ...previous, [id]: info })
  }, [])
  const displayedPart = (part: HardwareComponent) => dragPreview?.id === part.id ? { ...part, x: dragPreview.x, y: dragPreview.y } : part
  const selectedIsBoard = selectedPart?.id === 'board' || (selectedPart && catalogFor(selectedPart)?.category === 'boards')
  const selectedDisplay = selectedPart && displayedPart(selectedPart)
  const selectedRadians = (selectedDisplay?.rotation ?? 0) * Math.PI / 180
  const selectedCorners = [{ x: 0, y: 0 }, { x: selectedSize.width, y: 0 }, { x: 0, y: selectedSize.height }, { x: selectedSize.width, y: selectedSize.height }].map(point => ({
    x: point.x * Math.cos(selectedRadians) - point.y * Math.sin(selectedRadians),
    y: point.x * Math.sin(selectedRadians) + point.y * Math.cos(selectedRadians),
  }))
  const selectedActionsPosition = selectedDisplay && {
    left: selectedDisplay.x + (Math.min(...selectedCorners.map(point => point.x)) + Math.max(...selectedCorners.map(point => point.x))) / 2,
    top: selectedDisplay.y + Math.max(...selectedCorners.map(point => point.y)) + 12,
  }
  useEffect(() => {
    if (mutationDisabled || activeView !== 'circuit') dragCleanup.current?.()
    if (canvasLocked) {
      setWireStart(null)
      setWireDetails(null)
    }
  }, [mutationDisabled, activeView, canvasLocked])

  const startPartDrag = (part: HardwareComponent, event: ReactPointerEvent<HTMLElement>) => {
    if (canvasLocked || mutationDisabled || busyRef.current || event.button !== 0 || dragCleanup.current || panMode || spaceHeldRef.current) return
    // Let clicks on pins, live-control badges, or action toolbars pass through untouched
    if (event.target instanceof HTMLElement && event.target.closest('.hw-pin, .hw-part-input-badge, .hw-part-actions')) return
    event.preventDefault()
    event.stopPropagation()
    setSelected(part.id)
    setWireDetails(null)
    const target = event.currentTarget
    const pointerId = event.pointerId
    const viewport = canvasViewport.current
    const startX = event.clientX
    const startY = event.clientY
    const scrollLeft = viewport?.scrollLeft ?? 0
    const scrollTop = viewport?.scrollTop ?? 0
    let moved = false
    let previewFrame: number | null = null
    let pendingPreview: { id: string; x: number; y: number } | null = null
    const coordinates = (pointer: PointerEvent) => {
      const rawX = Math.max(0, part.x + (pointer.clientX - startX + (viewport?.scrollLeft ?? 0) - scrollLeft) / zoom)
      const rawY = Math.max(30, part.y + (pointer.clientY - startY + (viewport?.scrollTop ?? 0) - scrollTop) / zoom)
      const shouldSnap = snapToGrid && !pointer.altKey
      return {
        x: snapCoordinate(rawX, 10, shouldSnap),
        y: snapCoordinate(rawY, 10, shouldSnap),
      }
    }
    const cancelPreviewFrame = () => {
      if (previewFrame !== null) cancelAnimationFrame(previewFrame)
      previewFrame = null
      pendingPreview = null
    }
    const cleanup = () => {
      cancelPreviewFrame()
      window.removeEventListener('pointermove', move)
      window.removeEventListener('pointerup', up)
      window.removeEventListener('pointercancel', cancel)
      if (target.hasPointerCapture(pointerId)) target.releasePointerCapture(pointerId)
      dragCleanup.current = null
    }
    const cancel = () => { cleanup(); setDragPreview(null) }
    const move = (pointer: PointerEvent) => {
      if (pointer.pointerId !== pointerId) return
      if (!moved && Math.hypot(pointer.clientX - startX, pointer.clientY - startY) < 4) return
      if (!moved) {
        moved = true
        try { target.setPointerCapture(pointerId) } catch { /* synthetic pointer event */ }
      }
      pendingPreview = { id: part.id, ...coordinates(pointer) }
      if (previewFrame !== null) return
      previewFrame = requestAnimationFrame(() => {
        previewFrame = null
        if (pendingPreview) setDragPreview(pendingPreview)
      })
    }
    const up = (pointer: PointerEvent) => {
      if (pointer.pointerId !== pointerId) return
      cleanup()
      if (!moved) { setDragPreview(null); return }
      const point = coordinates(pointer)
      const x = Math.round(point.x)
      const y = Math.round(point.y)
      if ((x === part.x && y === part.y) || busyRef.current || projectRef.current?.id !== projectId) { setDragPreview(null); return }
      setDragPreview({ id: part.id, x, y })
      void perform('Moving component', async () => {
        try { await command('modify_component', { id: part.id, x, y }, true) }
        finally { setDragPreview(null) }
      })
    }
    dragCleanup.current = cancel
    window.addEventListener('pointermove', move)
    window.addEventListener('pointerup', up)
    window.addEventListener('pointercancel', cancel)
  }

  const startCanvasPan = (event: ReactPointerEvent<HTMLDivElement>) => {
    const viewport = canvasViewport.current
    if (!viewport || panCleanup.current || dragCleanup.current) return
    const isMiddle = event.button === 1
    const isHandDrag = event.button === 0 && (panMode || spaceHeldRef.current)
    const isBackgroundSurface =
      event.target === viewport ||
      (event.target instanceof Element &&
        (event.target.classList.contains('hw-canvas') ||
          event.target.classList.contains('hw-canvas-world') ||
          event.target.classList.contains('hw-wires')))
    // In Sim Mode, ordinary background clicks/drags do NOT pan so the bench stays rock-steady
    const isEditBackgroundDrag = event.button === 0 && !canvasLocked && !wireStart && isBackgroundSurface
    if (!isMiddle && !isHandDrag && !isEditBackgroundDrag) return

    event.preventDefault()
    const pointerId = event.pointerId
    const startX = event.clientX
    const startY = event.clientY
    const originLeft = viewport.scrollLeft
    const originTop = viewport.scrollTop
    let didPan = false

    const cleanup = () => {
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', onUp)
      window.removeEventListener('pointercancel', onCancel)
      setIsPanning(false)
      panCleanup.current = null
    }
    const onMove = (pointer: PointerEvent) => {
      if (pointer.pointerId !== pointerId) return
      const dx = pointer.clientX - startX
      const dy = pointer.clientY - startY
      if (!didPan && Math.hypot(dx, dy) < 4) return
      if (!didPan) {
        didPan = true
        setIsPanning(true)
      }
      viewport.scrollLeft = Math.max(0, originLeft - dx)
      viewport.scrollTop = Math.max(0, originTop - dy)
    }
    const onUp = (pointer: PointerEvent) => {
      if (pointer.pointerId !== pointerId) return
      cleanup()
      // Clicking empty canvas in Edit Mode clears selection & wire inspector
      if (!didPan && isEditBackgroundDrag) {
        setSelected('')
        setWireDetails(null)
      }
    }
    const onCancel = () => cleanup()
    panCleanup.current = cleanup
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', onUp)
    window.addEventListener('pointercancel', onCancel)
  }

  const handleCanvasWheel = (event: ReactWheelEvent<HTMLDivElement>) => {
    if (!event.ctrlKey && !event.metaKey) return
    const viewport = canvasViewport.current
    if (!viewport) return
    event.preventDefault()
    const rect = viewport.getBoundingClientRect()
    const offsetX = event.clientX - rect.left
    const offsetY = event.clientY - rect.top
    const factor = event.deltaY < 0 ? 1.1 : 1 / 1.1
    const nextZoom = Math.min(2.5, Math.max(0.25, Math.round(zoom * factor * 100) / 100))
    if (nextZoom === zoom) return
    const anchored = zoomAroundPoint({
      currentZoom: zoom,
      nextZoom,
      scrollLeft: viewport.scrollLeft,
      scrollTop: viewport.scrollTop,
      offsetX,
      offsetY,
    })
    setZoom(anchored.zoom)
    requestAnimationFrame(() => {
      viewport.scrollLeft = anchored.scrollLeft
      viewport.scrollTop = anchored.scrollTop
    })
  }
  const endpointOptions = useMemo(() => project?.components.flatMap(part => catalogPins(catalogFor(part)).map(pin => ({ value: JSON.stringify({ component: part.id, pin }), label: `${part.id} · ${pin}` }))) ?? [], [project?.components, catalogFor])
  const pinPosition = (endpoint: WireEndpoint) => {
    const canonical = project?.components.find(part => part.id === endpoint.component)
    const part = canonical && displayedPart(canonical)
    const info = pins[endpoint.component] ?? []
    const aliases = [endpoint.pin, endpoint.pin.replace(/^D(?=\d)/, ''), endpoint.pin === 'GND' ? 'GND.1' : endpoint.pin, endpoint.pin === 'TX' ? '1' : endpoint.pin === 'RX' ? '0' : endpoint.pin]
    const pin = aliases.map(name => info.find(pin => pin.name === name)).find(Boolean)
    if (!part || pin?.x === undefined || pin.y === undefined) return null
    const radians = part.rotation * Math.PI / 180
    return { x: part.x + pin.x * Math.cos(radians) - pin.y * Math.sin(radians), y: part.y + pin.x * Math.sin(radians) + pin.y * Math.cos(radians) }
  }
  const revealPin = (endpoint: WireEndpoint) => {
    const point = pinPosition(endpoint)
    const viewport = canvasViewport.current
    if (!point || !viewport) return
    setSelected(endpoint.component)
    viewport.scrollTo({left:Math.max(0,point.x*zoom-viewport.clientWidth/2),top:Math.max(0,point.y*zoom-viewport.clientHeight/2),behavior:window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth'})
  }
  const unresolvedWires = project?.wires.filter(wire => !pinPosition(wire.from) || !pinPosition(wire.to)) ?? []
  const choosePin = (endpoint: WireEndpoint) => {
    if (mutationDisabled) return
    if (!wireStart) { setWireStart(endpoint); return }
    if (JSON.stringify(endpoint) === JSON.stringify(wireStart)) { setWireStart(null); return }
    void perform('Connecting wire', async () => {
      await command('connect_wire', { from: wireStart, to: endpoint, color: wireColor }, true)
      setWireStart(null)
    })
  }
  const visibleCatalog = useMemo(() => catalog.filter(item => visibleForBuilding(item, project?.board ?? 'unselected')), [catalog, project?.board])
  const categories = useMemo(() => [...new Set(visibleCatalog.map(item => item.category ?? 'other'))].sort((a, b) => categoryOrder.indexOf(a) - categoryOrder.indexOf(b)), [visibleCatalog])
  const selectedBoard = knownCatalog.find(item => catalogType(item) === project?.board)
  const remoteSimulation = isRemoteSimulationBoard(project?.board) && selectedBoard?.simulation === 'remote'
  const runBlocker = !project || project.board === 'unselected' ? 'Select a board before running a simulation.'
    : selectedBoard?.simulation === 'unavailable' ? `Simulation is currently unavailable for ${selectedBoard.name}. You can still build the circuit and write source code. ${selectedBoard.unavailable_reason || ''}`
    : !remoteSimulation && connection !== 'Connected' && connection !== 'Replaced' ? browserRuntimeNotice(connection)
    : busy ? 'Wait for the current operation to finish.' : ''
  // Reusing the live bridge keeps the local emulator, its samples and its serial
  // buffer; remounting the whole runtime is only the fallback when none exists.
  // The simulator runs in this page, so its failures never reach the server log on their
  // own. Copying the snapshot makes a report exact instead of a screenshot.
  const copyDiagnostics = async () => {
    const snapshot = runtime?.diagnosticsSnapshot() ?? { summary: { runtime: 'not attached' }, events: [] }
    const text = JSON.stringify(snapshot, null, 2)
    try {
      await navigator.clipboard.writeText(text)
      setNotice('Runtime diagnostics copied to the clipboard.')
    } catch {
      setToolOutput(text)
      setDock('tools')
      setConsoleOpen(true)
      setNotice('Clipboard unavailable; diagnostics are shown in Tools.')
    }
  }
  // Report why Run is unavailable (unsaved edits, stale artifact, no relay). A disabled
  // button is otherwise invisible to the server log and to a bug report.
  useEffect(() => {
    if (!project || remoteSimulation) return
    runtime?.noteRunBlocked(runBlocker === 'Wait for the current operation to finish.' ? '' : runBlocker)
  }, [runBlocker, runtime, project, remoteSimulation])

  const reconnectRuntime = () => {
    if (runtime) runtime.reconnectNow()
    else setSession(value => value + 1)
  }
  const worldSize = useMemo(
    () => computeWorldSize((project?.components ?? []).map(part => displayedPart(part))),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [project?.components, dragPreview],
  )

  const activeNet = useMemo(() => {
    if (!project || canvasLocked) return null
    if (hoveredPin) return traceHighlightedNet(project.components, project.wires, { kind: 'pin', endpoint: hoveredPin })
    if (hoveredWireId) return traceHighlightedNet(project.components, project.wires, { kind: 'wire', wireId: hoveredWireId })
    if (wireDetails) return traceHighlightedNet(project.components, project.wires, { kind: 'wire', wireId: wireDetails.id })
    if (wireStart) return traceHighlightedNet(project.components, project.wires, { kind: 'pin', endpoint: wireStart })
    return null
  }, [project, canvasLocked, hoveredPin, hoveredWireId, wireDetails, wireStart])

  const changeView = (next: HardwareWorkspaceView) => { setLocalView(next); onViewChange?.(next); setTab('circuit') }
  const fitCanvas = useCallback(() => {
    const viewport = canvasViewport.current
    if (!viewport) return
    const parts = projectRef.current?.components ?? []
    if (!parts.length) {
      setZoom(1)
      viewport.scrollTo({ left: 0, top: 0, behavior: 'smooth' })
      return
    }
    const minX = Math.max(0, Math.min(...parts.map(p => p.x)) - 60)
    const minY = Math.max(0, Math.min(...parts.map(p => p.y)) - 60)
    const maxX = Math.max(...parts.map(p => p.x + 220)) + 60
    const maxY = Math.max(...parts.map(p => p.y + 180)) + 60
    const spanW = Math.max(400, maxX - minX)
    const spanH = Math.max(300, maxY - minY)
    const nextZoom = Math.min(1.5, Math.max(0.25, Math.round(Math.min((viewport.clientWidth - 48) / spanW, (viewport.clientHeight - 48) / spanH) * 100) / 100))
    setZoom(nextZoom)
    requestAnimationFrame(() => {
      viewport.scrollTo({
        left: Math.max(0, minX * nextZoom - (viewport.clientWidth - spanW * nextZoom) / 2),
        top: Math.max(0, minY * nextZoom - (viewport.clientHeight - spanH * nextZoom) / 2),
        behavior: 'smooth',
      })
    })
  }, [])

  // Spacebar hand-pan & Edit-Mode studio shortcuts (strictly disabled in Sim Mode / while running!)
  useEffect(() => {
    const isEditable = (target: EventTarget | null) => {
      if (!(target instanceof HTMLElement)) return false
      return target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.tagName === 'SELECT' || target.isContentEditable
    }
    const modalOpen = sketchOpen || scopeOpen || flashOpen || networkOpen || configOpen
    const onKeyDown = (event: KeyboardEvent) => {
      if (modalOpen || isEditable(event.target)) return
      if (event.code === 'Space' && !canvasLocked && activeView === 'circuit') {
        if (!spaceHeldRef.current) {
          spaceHeldRef.current = true
          setSpaceHeld(true)
        }
        event.preventDefault()
        return
      }
      if (event.key === 'Escape') {
        if (wireStart) { setWireStart(null); return }
        if (wireDetails) { setWireDetails(null); return }
        if (selected && !canvasLocked) { setSelected(''); return }
        return
      }
      if (activeView !== 'circuit') return
      if ((event.key === 'f' || event.key === 'F') && !event.ctrlKey && !event.metaKey && !canvasLocked) {
        event.preventDefault()
        fitCanvas()
        return
      }
      // Every mutation shortcut below is strictly forbidden in Sim Mode or while running
      if (canvasLocked || mutationDisabled || !projectRef.current) return

      if ((event.key === 'g' || event.key === 'G') && !event.ctrlKey && !event.metaKey) {
        event.preventDefault()
        setSnapToGrid(v => !v)
        return
      }
      if ((event.key === 'z' || event.key === 'Z') && (event.ctrlKey || event.metaKey) && !event.shiftKey) {
        if (projectRef.current.history.length > 0) {
          event.preventDefault()
          void perform('Undoing', async () => { await command('undo', {}, true) })
        }
        return
      }
      if ((event.key === 'r' || event.key === 'R') && !event.ctrlKey && !event.metaKey && selectedPart) {
        event.preventDefault()
        void perform('Rotating component', async () => {
          await command('modify_component', { id: selectedPart.id, rotation: (selectedPart.rotation + 90) % 360 }, true)
        })
        return
      }
      if ((event.key === 'd' || event.key === 'D') && (event.ctrlKey || event.metaKey) && selectedPart && !selectedIsBoard) {
        event.preventDefault()
        void perform('Duplicating component', async () => {
          const value = await command('add_component', {
            type: selectedPart.type,
            x: selectedPart.x + 30,
            y: selectedPart.y + 30,
            rotation: selectedPart.rotation,
            properties: selectedPart.properties,
          }, true)
          if (isHardwareProject(value)) {
            const added = value.components.find(p => !projectRef.current?.components.some(prev => prev.id === p.id))
            if (added) setSelected(added.id)
          }
        })
        return
      }
      if ((event.key === 'Delete' || event.key === 'Backspace') && !event.ctrlKey && !event.metaKey) {
        if (wireDetails) {
          const wid = wireDetails.id
          event.preventDefault()
          setWireDetails(null)
          void perform('Deleting wire', async () => { await command('remove_wire', { id: wid }, true) })
          return
        }
        if (selectedPart && selectedPart.id !== 'board' && !selectedIsBoard) {
          const pid = selectedPart.id
          event.preventDefault()
          void perform('Removing component', async () => {
            await command('remove_component', { id: pid }, true)
            setSelected('')
          })
        }
      }
    }
    const onKeyUp = (event: KeyboardEvent) => {
      if (event.code === 'Space' && spaceHeldRef.current) {
        spaceHeldRef.current = false
        setSpaceHeld(false)
      }
    }
    const onBlur = () => {
      if (spaceHeldRef.current) {
        spaceHeldRef.current = false
        setSpaceHeld(false)
      }
    }
    window.addEventListener('keydown', onKeyDown)
    window.addEventListener('keyup', onKeyUp)
    window.addEventListener('blur', onBlur)
    return () => {
      window.removeEventListener('keydown', onKeyDown)
      window.removeEventListener('keyup', onKeyUp)
      window.removeEventListener('blur', onBlur)
    }
  }, [
    activeView,
    canvasLocked,
    fitCanvas,
    configOpen,
    flashOpen,
    mutationDisabled,
    networkOpen,
    scopeOpen,
    selected,
    selectedIsBoard,
    selectedPart,
    sketchOpen,
    wireDetails,
    wireStart,
  ])
  useEffect(() => {
    const dialog = sketchDialog.current
    if (sketchOpen && dialog && !dialog.open) dialog.showModal()
    if (!sketchOpen && dialog?.open) dialog.close()
  }, [sketchOpen])
  useEffect(() => {
    // The schematic studio's Sketch button shares this firmware editor.
    const open = () => setSketchOpen(true)
    window.addEventListener('wireup:open-sketch', open)
    return () => window.removeEventListener('wireup:open-sketch', open)
  }, [])
  useEffect(() => {
    const dialog = scopeDialog.current
    if (scopeOpen && dialog && !dialog.open) dialog.showModal()
    if (!scopeOpen && dialog?.open) dialog.close()
  }, [scopeOpen])

  const interactiveParts = project?.components.filter(part => hasComponentInputs(part.type)) ?? []
  const activeInputPart = interactiveParts.find(part => part.id === activeInputPartId) ?? null

  // Keyboard shortcut bindings for pushbuttons while simulation is running
  useEffect(() => {
    if (!results?.running || !runtime || !project) return
    const boundButtons = project.components
      .filter(part => part.type === 'pushbutton' || part.type === 'pushbutton-6mm')
      .map(part => {
        const rawKey = sessionKeyBindings[part.id] ?? (typeof part.properties?.key === 'string' ? part.properties.key : '')
        return rawKey ? { id: part.id, normKey: normalizeBoundKey(rawKey) } : null
      })
      .filter((entry): entry is { id: string; normKey: string } => entry !== null)
    if (!boundButtons.length) return

    const heldIds = new Set<string>()
    const isEditable = (target: EventTarget | null) => {
      if (!(target instanceof HTMLElement)) return false
      return target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.tagName === 'SELECT' || target.isContentEditable
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.repeat || event.ctrlKey || event.metaKey || event.altKey || isEditable(event.target)) return
      const key = normalizeBoundKey(event.key)
      const matches = boundButtons.filter(btn => btn.normKey === key)
      if (!matches.length) return
      event.preventDefault()
      for (const btn of matches) {
        heldIds.add(btn.id)
        runtime.dispatchElementEvent(btn.id, 'button-press', { pressed: true })
      }
    }
    const onKeyUp = (event: KeyboardEvent) => {
      const key = normalizeBoundKey(event.key)
      const matches = boundButtons.filter(btn => btn.normKey === key)
      for (const btn of matches) {
        if (heldIds.delete(btn.id)) {
          runtime.dispatchElementEvent(btn.id, 'button-release', { pressed: false })
        }
      }
    }
    const releaseAll = () => {
      for (const id of heldIds) runtime.dispatchElementEvent(id, 'button-release', { pressed: false })
      heldIds.clear()
    }
    window.addEventListener('keydown', onKeyDown)
    window.addEventListener('keyup', onKeyUp)
    window.addEventListener('blur', releaseAll)
    return () => {
      window.removeEventListener('keydown', onKeyDown)
      window.removeEventListener('keyup', onKeyUp)
      window.removeEventListener('blur', releaseAll)
      releaseAll()
    }
  }, [results?.running, runtime, project, sessionKeyBindings])

  // Columns: catalog stack | simulator | file viewer. Hidden panels must not
  // leave an empty grid column or the simulator lands in it.
  const sidebarVisible = layout.sidebarOpen && activeSurface !== 'software' && !(activeView === 'schematic' && activeSurface === 'hardware')
  const workbenchColumns = [
    ...(sidebarVisible ? [`${layout.sidebar}px`] : []),
    'minmax(0,1fr)',
    ...(!embedded && layout.filesOpen ? [`${layout.viewer}px`] : []),
  ].join(' ')

  return <main className="hardware-workspace" data-mobile-tab={tab} data-surface={activeSurface} style={embedded ? { height: '100%', minHeight: 0 } : undefined}>
    {!embedded && <header className="hw-header">
      <Link to="/" className="hw-brand" aria-label="WireUp home"><img src="/wireup-logo.png" alt="" /><span>WireUp</span></Link>
      <span className="hw-header-divider" /><Link to="/projects" className="hw-project-link"><FolderOpen size={15} /> Projects</Link>
      {project && <><ChevronRight size={14} className="hw-muted" /><span className="hw-project-title">{project.name}</span><span className="hw-chip">{project.board === 'unselected' ? 'Board not selected' : project.board}</span></>}
      <span className="hw-header-spacer" />
      {softwareToggleVisible && onSurfaceChange && (
        <div className="hw-surface-toggle" role="tablist" aria-label="Workspace mode">
          <button
            type="button"
            role="tab"
            aria-selected={activeSurface === 'hardware'}
            className={activeSurface === 'hardware' ? 'active' : ''}
            onClick={() => onSurfaceChange('hardware')}
          >
            <Cpu size={13} /> Hardware
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeSurface === 'software'}
            className={activeSurface === 'software' ? 'active' : ''}
            onClick={() => onSurfaceChange('software')}
          >
            <Globe size={13} /> Software
          </button>
        </div>
      )}
      <span className="hw-local"><span /> Local workspace</span>
      <button
        type="button"
        className="hw-icon-button hw-theme-toggle"
        aria-label={theme === 'dark' ? 'Switch to light mode' : 'Switch to dark mode'}
        title={theme === 'dark' ? 'Light mode' : 'Dark mode'}
        onClick={toggleTheme}
      >
        {theme === 'dark' ? <Sun size={15} /> : <Moon size={15} />}
      </button>
      <Link to="/" className="hw-icon-button" aria-label="Back to chat"><ArrowLeft size={16} /></Link>
    </header>}
    {error && <div role="alert" className="hw-alert"><span>{error}</span>{dirty && project && <button onClick={() => { acceptProject(project, true); setError(''); setNotice('Loaded server firmware. Unsaved editor changes discarded.') }}>Load server firmware</button>}<button onClick={() => setError('')} aria-label="Dismiss error">×</button></div>}
    {notice && <div role="status" className="hw-notice">{notice}</div>}
    {loading ? <WorkspaceLoading/> : !project ? <section className="flex min-h-0 flex-1 items-center justify-center p-6"><div className="w-full max-w-md rounded-xl border border-[#28292e] bg-[#151619] p-6"><h1 className="text-lg font-semibold">Unable to open this project</h1><p role="alert" className="mt-3 text-sm leading-6 text-[#8f929a]">{loadError || 'The project could not be loaded.'}</p><p className="mt-3 text-xs leading-5 text-[#6b6e76]">If the hardware service is unavailable, start the backend and retry. Project creation remains on the WireUp home page.</p><div className="mt-5 flex flex-wrap gap-3">{projectId && <button type="button" onClick={() => setLoadAttempt(value => value + 1)} className="rounded-lg bg-[#4a8fd9] px-4 py-2 text-sm font-medium text-white">Retry loading</button>}<Link to="/" className="rounded-lg border border-[#33353b] px-4 py-2 text-sm">Back to home</Link><Link to="/projects" className="rounded-lg border border-[#33353b] px-4 py-2 text-sm">All projects</Link></div></div></section> : <>
      <nav className="hw-mobile-tabs" aria-label="Workspace panels">{(['circuit', 'parts', 'files'] as const).map(value => <button key={value} className={tab === value ? 'active' : ''} onClick={() => setTab(value)}>{value === 'circuit' ? (activeSurface === 'software' ? 'Software' : 'Canvas') : value === 'parts' ? (activeSurface === 'software' ? 'Files' : 'Parts') : 'Files'}</button>)}</nav>
      <div className={`hw-workbench${activeView === 'schematic' && activeSurface === 'hardware' ? ' is-schematic' : ''}${activeView === 'bench3d' && activeSurface === 'hardware' ? ' is-bench3d' : ''}${activeSurface === 'software' ? ' is-software' : ''}`} style={{ gridTemplateColumns: workbenchColumns, '--hw-sidebar': sidebarVisible ? `${layout.sidebar}px` : '0px', '--hw-viewer': !embedded && layout.filesOpen ? `${layout.viewer}px` : '0px', '--hw-catalog-split': `${layout.catalogSplit}px` } as CSSProperties}>
        <div className="hw-resizer hw-resizer-col" data-side="left" data-closed={!layout.sidebarOpen} data-collapsed={layout.sidebarOpen && layout.sidebar <= 8} data-active={resizing === 'sidebar'} role="separator" aria-orientation="vertical" aria-label="Resize catalog column" onPointerDown={startResize('sidebar')} />
        {!layout.sidebarOpen && <button type="button" className="hw-panel-reopen hw-panel-reopen-left" title="Show catalog and files" onClick={() => setLayout(previous => ({ ...previous, sidebarOpen: true }))}><ChevronRight size={13} /> Parts</button>}
        {!embedded && <div className="hw-resizer hw-resizer-col" data-side="right" data-closed={!layout.filesOpen} data-collapsed={layout.filesOpen && layout.viewer <= 8} data-active={resizing === 'viewer'} role="separator" aria-orientation="vertical" aria-label="Resize file viewer" onPointerDown={startResize('viewer')} />}
        {!embedded && !layout.filesOpen && <button type="button" className="hw-panel-reopen hw-panel-reopen-right" title="Show file viewer" onClick={() => setLayout(previous => ({ ...previous, filesOpen: true }))}>Files <ChevronRight size={13} /></button>}
        <aside className="hw-sidebar hw-left-column" hidden={activeSurface === 'software' || !layout.sidebarOpen}>
          <div className="hw-left-top">
          <div className="hw-panel-heading"><Cpu size={15} /> Components <span>{project.components.length}</span><button type="button" aria-label="Close catalog and files" title="Close catalog and files" onClick={() => setLayout(previous => ({ ...previous, sidebarOpen: false }))}><X size={12} /></button></div>
          <label className="hw-search"><Search size={14} /><input aria-label="Search components" placeholder="Search catalog…" value={query} onChange={event => setQuery(event.target.value)} /></label>
          <div className="hw-catalog">{categories.map(category => <details className="hw-category" key={category} open><summary>{categoryNames[category] ?? category}<span>{visibleCatalog.filter(item => (item.category ?? 'other') === category).length}</span><ChevronDown size={12} /></summary><div className="hw-category-grid">{visibleCatalog.filter(item => (item.category ?? 'other') === category).map(item => <button key={catalogType(item)} className="hw-catalog-card" aria-label={`Add ${item.name} ${item.category ?? 'component'}`} title={item.description ?? item.name} disabled={mutationDisabled || (item.category === 'boards' && item.supported_board === false) || catalogType(item) === project.board} onClick={() => void perform('Adding component', async () => { const count = projectRef.current?.components.length ?? 0; await command('add_component', { type: catalogType(item), x: 380 + count % 3 * 110, y: 100 + Math.floor(count / 3) * 110 }, true) })}><CatalogThumbnail type={catalogType(item)} name={item.name} thumbnail={item.thumbnail} /><strong>{item.name}</strong><small>{item.category === 'boards' ? item.simulation === 'browser' ? 'Browser simulation' : item.compile ? 'Compile · emulator setup needed' : 'Placement · native runtime needed' : item.simulation_boards?.includes(project.board) ? 'Peripheral simulation' : project.board.startsWith('esp32-') && ['ssd1306', 'ssd1306-i2c-4pin'].includes(catalogType(item)) ? 'Guest framebuffer simulation' : item.spice_model ? 'Electrical model · DC / transient' : !catalogPins(item).length ? 'Placement only' : `${catalogPins(item).length} verified pins · simulation not integrated`}</small><Plus className="hw-card-add" size={12} /></button>)}</div></details>)}{!visibleCatalog.length && <p className="hw-catalog-empty">No components match this search.</p>}</div>
          <div className="hw-panel-heading">In this circuit</div>
          <div className="hw-component-list">{project.components.map(part => <button key={part.id} className={selected === part.id ? 'active' : ''} onClick={() => setSelected(part.id)}><Cpu size={14} /><span>{part.id}<small>{part.type}</small></span></button>)}</div>
          {!simMode && selectedPart && <section className="hw-inspector"><div className="hw-panel-heading">Properties <button aria-label={`Remove ${selectedPart.id}`} disabled={mutationDisabled || selectedPart.id === 'board'} onClick={() => void perform('Removing component', async () => { await command('remove_component', { id: selectedPart.id }, true); setSelected('') })}><Trash2 size={13} /></button></div>
            <div className="hw-position">{(['x', 'y', 'rotation'] as const).map(key => <label key={key}>{key}<input aria-label={`Component ${key}`} type="number" value={position[key]} onChange={event => setPosition({ ...position, [key]: Number(event.target.value) })} /></label>)}</div>
            <textarea aria-label="Component properties JSON" value={properties} onChange={event => setProperties(event.target.value)} rows={4} spellCheck={false} />
            <button disabled={mutationDisabled} onClick={() => void perform('Updating component', async () => { const value: unknown = JSON.parse(properties); if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Properties must be a JSON object.'); await command('modify_component', { id: selectedPart.id, ...position, properties: value }, true) })}><Check size={14} /> Apply properties</button>
          </section>}
          <section className="hw-wiring"><div className="hw-panel-heading">Connections <span>{project.wires.length}</span></div>
            <select aria-label="Wire from pin" value={from} onChange={event => setFrom(event.target.value)}><option value="">From pin…</option>{endpointOptions.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}</select>
            <select aria-label="Wire to pin" value={to} onChange={event => setTo(event.target.value)}><option value="">To pin…</option>{endpointOptions.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}</select>
            <div className="hw-wire-add"><input type="color" aria-label="Wire color" value={wireColor} onChange={event => setWireColor(event.target.value)} /><button disabled={mutationDisabled || !from || !to || from === to} onClick={() => void perform('Connecting wire', async () => { await command('connect_wire', { from: JSON.parse(from), to: JSON.parse(to), color: wireColor }, true); setFrom(''); setTo('') })}><Plus size={13} /> Connect</button></div>
            {project.wires.map(wire => <div className="hw-wire-row" key={wire.id}><i style={{ background: wire.color }} /><span>{wire.from.component}.{wire.from.pin}<small>→ {wire.to.component}.{wire.to.pin}</small></span><button aria-label={`Delete wire ${wire.id}`} disabled={mutationDisabled} onClick={() => void perform('Deleting wire', async () => { await command('remove_wire', { id: wire.id }, true) })}><Trash2 size={12} /></button></div>)}
          </section>
          </div>
          <div className="hw-left-bottom">{fileListSlot}</div>
        </aside>
        {sidebarVisible && <div className="hw-resizer hw-resizer-row hw-left-split" data-active={resizing === 'catalogSplit'} role="separator" aria-orientation="horizontal" aria-label="Resize catalog height" onPointerDown={startResize('catalogSplit')} />}
        {softwareToggleVisible && renderSoftwareSurface?.({ project, runtime, results, visible: activeSurface === 'software' })}
        <section className="hw-center hw-hw-center" hidden={activeSurface === 'software'}>
      <nav className="hw-toolbar" aria-label="Hardware actions">
        <div className="hw-view-tabs" role="tablist" aria-label="Design view"><button role="tab" aria-selected={activeView === 'circuit'} onClick={() => changeView('circuit')}><CircuitBoard size={15} /> Circuit</button><button role="tab" aria-selected={activeView === 'schematic'} onClick={() => changeView('schematic')}><Zap size={15} /> Schematic</button><button role="tab" aria-selected={activeView === 'bench3d'} onClick={() => changeView('bench3d')}><Box size={15} /> 3D Bench</button><button role="tab" aria-selected={activeView === 'prototype'} onClick={() => changeView('prototype')}><FlaskConical size={15} /> Prototype</button></div>        <div className="hw-actions">
          {activeView === 'circuit' && analysisSlot}
          {activeView === 'circuit' && <button className="hw-sketch-button" aria-haspopup="dialog" onClick={() => { setTab('circuit'); setSketchOpen(true) }}><Code2 size={15} /><span>Sketch</span>{dirty && <i className="hw-unsaved" />}</button>}
          {activeView === 'circuit' && <button className="hw-scope-button" aria-haspopup="dialog" onClick={() => { setTab('circuit'); setScopeOpen(true) }}><Waves size={15} /><span>Oscilloscope</span></button>}
          <button aria-label="Save" disabled={!!busy || !!results?.running} onClick={() => void perform('Saving firmware', async () => { await saveFirmwareSource(); setNotice('Firmware saved to the canonical project.') })}><Save size={15} /><span>Save</span>{dirty && <i className="hw-unsaved" />}</button>
          <button aria-label="Undo last change" disabled={mutationDisabled || !project.history.length} onClick={() => void perform('Undoing', async () => { await command('undo', {}, true) })}><Undo2 size={15} /></button>
          <button disabled={!!busy || !!results?.running || project.board === 'unselected' || knownCatalog.find(item => catalogType(item) === project.board)?.compile === false} onClick={() => void perform('Checking firmware settings', requestConfiguredCompile)}><Wrench size={15} /><span>{busy === 'Compiling firmware' ? 'Compiling…' : 'Compile'}</span></button>
          {results?.running ? <button className="hw-stop" disabled={!!busy || (!remoteSimulation && connection !== 'Connected')} onClick={() => void perform('Stopping simulation', async () => { const value = await command('stop_simulation'); if (remoteSimulation && projectRef.current) setResults(remoteRuntimeResults(value, projectRef.current.board)) })}><Square size={14} fill="currentColor" /> Stop</button> : <button className="hw-primary" title={runBlocker || (remoteSimulation ? 'Run compiled firmware in remote QEMU' : 'Run compiled firmware in the browser emulator')} disabled={!!runBlocker} onClick={() => void perform('Starting simulation', () => startSimulation())}><Play size={14} fill="currentColor" /> Run</button>}
        </div>
      </nav>
      {!results?.running && results?.stop_reason && <div role="alert" className="hw-notice">{results.stop_reason}</div>}
      {results?.running && !remoteSimulation && connection !== 'Connected' && <div role="status" className="hw-notice">Backend relay: {connection}. The simulation keeps running in this tab; agent commands resume when the link returns.</div>}
      {results?.progress === 'stalled' && <div role="alert" className="hw-notice">The emulator is not advancing. Press Run to restart it from the beginning.</div>}
      {results?.running && !!results.wall_time_gap_ms && results.wall_time_gap_ms !== dismissedGap && <div role="status" className="hw-notice">Guest time did not advance for {(results.wall_time_gap_ms / 1000).toFixed(0)} s while this tab was hidden (browsers suspend background animation), so the sketch resumes as if that interval never happened.<button className="ml-3 underline" onClick={() => setDismissedGap(results.wall_time_gap_ms ?? 0)}>Dismiss</button></div>}
      {!results?.running && runBlocker && <div role="status" className="hw-notice">{runBlocker}{!remoteSimulation && connection !== 'Connected' && project?.board !== 'unselected' && selectedBoard?.simulation !== 'unavailable' && <button className="ml-3 underline" onClick={reconnectRuntime}>Reconnect runtime</button>}</div>}

          <div className="hw-design-surface">
          <div className="hw-circuit-panel" hidden={activeView !== 'circuit'}>
            {!project.components.length && <p className="p-4 text-center text-xs text-[#8f929a]">Your canvas is empty. Describe your project and answer the questions; the agent will select and place the board after confirmation.</p>}
            {unresolvedWires.length > 0 && <p className="hw-notice" role="status">{unresolvedWires.length} connection(s) are saved but their component pin layout is not ready. {unresolvedWires.map(wire => `${wire.from.component}.${wire.from.pin} → ${wire.to.component}.${wire.to.pin}`).join('; ')}</p>}
            <div
              className={`hw-canvas-viewport${canvasLocked ? ' is-locked' : ''}${isPanning ? ' is-panning' : ''}${panMode || spaceHeld ? ' is-hand-mode' : ''}${wireStart ? ' is-wiring' : ''}`}
              ref={canvasViewport}
              aria-label="Circuit canvas"
              onPointerDown={startCanvasPan}
              onWheel={handleCanvasWheel}
              onPointerMove={event => {
                if (!wireStart || canvasLocked) return
                const viewport = canvasViewport.current
                if (!viewport) return
                const rect = viewport.getBoundingClientRect()
                cursorPoint.current = {
                  x: (event.clientX - rect.left + viewport.scrollLeft) / zoom,
                  y: (event.clientY - rect.top + viewport.scrollTop) / zoom,
                }
                // Pointer events can fire several times per frame; only the last
                // position needs to drive the rubber-band preview.
                if (cursorFrame.current !== null) return
                cursorFrame.current = requestAnimationFrame(() => {
                  cursorFrame.current = null
                  setCursorWorld(cursorPoint.current)
                })
              }}
              onPointerLeave={() => {
                if (cursorFrame.current !== null) { cancelAnimationFrame(cursorFrame.current); cursorFrame.current = null }
                cursorPoint.current = null
                setCursorWorld(null)
              }}
              onContextMenu={event => {
                if (wireStart) {
                  event.preventDefault()
                  setWireStart(null)
                }
              }}
            >
              <div className="hw-canvas" style={{ width: worldSize.width * zoom, height: worldSize.height * zoom }}>
                <div className="hw-canvas-world" style={{ width: worldSize.width, height: worldSize.height, transform: `scale(${zoom})` }}>
                  <svg className="hw-wires" width={worldSize.width} height={worldSize.height} aria-label="Circuit wires">
                    {project.wires.map(wire => {
                      const start = pinPosition(wire.from)
                      const end = pinPosition(wire.to)
                      if (!start || !end) return null
                      const path = roundedWirePath(start, end)
                      const isNetActive = Boolean(activeNet?.wireIds.has(wire.id))
                      const isSelectedWire = wireDetails?.id === wire.id
                      return (
                        <g key={wire.id} className={isNetActive ? 'is-net-active' : undefined}>
                          {isNetActive && (
                            <path
                              d={path}
                              stroke={wire.color}
                              fill="none"
                              strokeWidth={isSelectedWire ? 9 : 7}
                              strokeOpacity={0.26}
                              pointerEvents="none"
                            />
                          )}
                          <path
                            d={path}
                            stroke={wire.color}
                            fill="none"
                            strokeWidth={isSelectedWire ? 5 : isNetActive ? 4 : 3}
                            pointerEvents="none"
                          />
                          {!canvasLocked && (
                            <path
                              className="hw-wire-hit"
                              d={path}
                              stroke="transparent"
                              fill="none"
                              strokeWidth="14"
                              tabIndex={0}
                              role="button"
                              aria-label={`Inspect wire ${wire.from.component}.${wire.from.pin} to ${wire.to.component}.${wire.to.pin}`}
                              onMouseEnter={() => setHoveredWireId(wire.id)}
                              onMouseLeave={() => setHoveredWireId(current => (current === wire.id ? null : current))}
                              onClick={event => {
                                event.stopPropagation()
                                setWireDetails({ id: wire.id, x: (start.x + end.x) / 2, y: (start.y + end.y) / 2 })
                              }}
                              onKeyDown={event => {
                                if (event.key === 'Enter' || event.key === ' ') {
                                  event.preventDefault()
                                  setWireDetails({ id: wire.id, x: (start.x + end.x) / 2, y: (start.y + end.y) / 2 })
                                }
                              }}
                            />
                          )}
                          {!canvasLocked && isSelectedWire && [wire.from, wire.to].map((endpoint, index) => {
                            const point = index === 0 ? start : end
                            return (
                              <g key={index} pointerEvents="none">
                                <circle cx={point.x} cy={point.y} r="8" fill="#0e1722" stroke="#c0e2ff" strokeWidth="2" />
                                <circle cx={point.x} cy={point.y} r="3" fill={wire.color} />
                                <rect x={point.x + 12} y={point.y - 20} width={Math.max(90, `${endpoint.component} · ${endpoint.pin}`.length * 7)} height="22" rx="5" fill="#1c2d40" stroke="#7899bc" />
                                <text x={point.x + 18} y={point.y - 5} fill="#e7f3ff" fontSize="11">{endpoint.component} · {endpoint.pin}</text>
                              </g>
                            )
                          })}
                        </g>
                      )
                    })}
                    {/* Live rubber-band wire preview while routing */}
                    {!canvasLocked && wireStart && (() => {
                      const startPos = pinPosition(wireStart)
                      const snapPos = hoveredPin ? pinPosition(hoveredPin) : null
                      const endPos = snapPos ?? cursorWorld
                      if (!startPos || !endPos) return null
                      const previewPath = roundedWirePath(startPos, endPos)
                      return (
                        <g className="hw-wire-preview-group" pointerEvents="none">
                          <path
                            className="hw-wire-preview"
                            d={previewPath}
                            stroke={wireColor}
                            fill="none"
                            strokeWidth="3"
                            strokeDasharray="6 5"
                          />
                          <circle cx={startPos.x} cy={startPos.y} r="5.5" fill={wireColor} />
                          <circle
                            cx={endPos.x}
                            cy={endPos.y}
                            r={snapPos ? 7.5 : 4}
                            fill={snapPos ? `${wireColor}33` : wireColor}
                            stroke={wireColor}
                            strokeWidth={snapPos ? 2 : 0}
                          />
                        </g>
                      )
                    })()}
                  </svg>
                  {!canvasLocked && wireDetails && project.wires.some(wire => wire.id === wireDetails.id) && (
                    <div
                      className="hw-wire-details"
                      role="dialog"
                      aria-label="Wire connection details"
                      style={{ left: Math.min(worldSize.width - 250, Math.max(10, wireDetails.x)), top: Math.min(worldSize.height - 170, Math.max(35, wireDetails.y)) }}
                    >
                      <header>
                        <strong>Wire connection</strong>
                        <button aria-label="Close wire details" onClick={() => setWireDetails(null)}><X size={14} /></button>
                      </header>
                      {project.wires.filter(wire => wire.id === wireDetails.id).map(wire => (
                        <div key={wire.id}>
                          <p><small>From</small><strong>{wire.from.component}</strong><span>Pin {wire.from.pin}</span><button onClick={() => revealPin(wire.from)} aria-label={`Show ${wire.from.component} pin ${wire.from.pin}`}>Show pin</button></p>
                          <p><small>To</small><strong>{wire.to.component}</strong><span>Pin {wire.to.pin}</span><button onClick={() => revealPin(wire.to)} aria-label={`Show ${wire.to.component} pin ${wire.to.pin}`}>Show pin</button></p>
                          <div className="hw-wire-details-actions">
                            <small>{wire.id}</small>
                            <button
                              type="button"
                              className="hw-wire-delete-btn"
                              aria-label={`Delete wire ${wire.id}`}
                              disabled={mutationDisabled}
                              onClick={() => {
                                const wid = wire.id
                                setWireDetails(null)
                                void perform('Deleting wire', async () => { await command('remove_wire', { id: wid }, true) })
                              }}
                            >
                              <Trash2 size={12} /> Delete
                            </button>
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                  {project.components.map(part => {
                    const inputDef = getComponentInputDef(part.type)
                    const boundKey = (part.type === 'pushbutton' || part.type === 'pushbutton-6mm')
                      ? (sessionKeyBindings[part.id] ?? (typeof part.properties?.key === 'string' ? part.properties.key : ''))
                      : ''
                    return (
                      <div
                        key={part.id}
                        ref={selected === part.id ? selectedElement : undefined}
                        className={`hw-canvas-part ${selected === part.id ? 'selected' : ''}${dragPreview?.id === part.id ? ' is-dragging' : ''}${results?.running ? ' is-running' : ''}${canvasLocked ? ' is-locked' : ' is-movable'}${results?.running && inputDef?.clickOpensPanelDuringRun ? ' is-sensor-clickable' : ''}${activeInputPartId === part.id ? ' is-input-open' : ''}`}
                        style={{ left: displayedPart(part).x, top: displayedPart(part).y, transform: `rotate(${part.rotation}deg)` }}
                        onPointerDown={event => startPartDrag(part, event)}
                        onClick={() => {
                          if (results?.running && inputDef?.clickOpensPanelDuringRun) {
                            setActiveInputPartId(part.id)
                            return
                          }
                          if (!canvasLocked) setSelected(part.id)
                        }}
                      >
                        <button
                          className="hw-part-handle"
                          aria-label={`Select ${part.id}`}
                          style={part.rotation === 180 ? { transform: 'rotate(180deg)' } : undefined}
                          onPointerDown={event => {
                            if (results?.running && inputDef) {
                              event.stopPropagation()
                              setActiveInputPartId(part.id)
                              return
                            }
                            if (canvasLocked) return
                            startPartDrag(part, event)
                          }}
                        >
                          {part.id}
                        </button>
                        {inputDef && (
                          <button
                            type="button"
                            className={`hw-part-input-badge ${activeInputPartId === part.id ? 'is-active' : ''}`}
                            aria-label={`Live controls for ${part.id}`}
                            title={`${inputDef.title} controls`}
                            onPointerDown={event => event.stopPropagation()}
                            onClick={event => {
                              event.stopPropagation()
                              setActiveInputPartId(current => (current === part.id ? null : part.id))
                            }}
                          >
                            <Sliders size={10} />
                            {boundKey ? <span>{formatBoundKeyLabel(boundKey)}</span> : null}
                          </button>
                        )}
                        <HardwarePart part={part} runtime={runtime} pinsChanged={pinsChanged} />
                        {(pins[part.id] ?? []).filter(pin => catalogPins(catalogFor(part)).includes(pin.name) && pin.x !== undefined && pin.y !== undefined).map(pin => {
                          const ep = { component: part.id, pin: pin.name }
                          const isNetPin = Boolean(activeNet?.endpoints.has(endpointKey(ep)))
                          return (
                            <button
                              key={pin.name}
                              title={`${part.id}.${pin.name}`}
                              aria-label={`Connect ${part.id} pin ${pin.name}`}
                              className={`hw-pin ${wireStart?.component === part.id && wireStart.pin === pin.name ? 'active' : ''}${isNetPin ? ' is-net-pin' : ''}`}
                              style={{ left: pin.x, top: pin.y }}
                              disabled={mutationDisabled}
                              onMouseEnter={() => { if (!canvasLocked) setHoveredPin(ep) }}
                              onMouseLeave={() => setHoveredPin(current => (current?.component === part.id && current.pin === pin.name ? null : current))}
                              onClick={event => { event.stopPropagation(); choosePin(ep) }}
                            />
                          )
                        })}
                      </div>
                    )
                  })}
                  {!canvasLocked && selectedPart && selectedActionsPosition && <div className="hw-part-actions" role="toolbar" aria-label={`Actions for ${selectedPart.id}`} style={selectedActionsPosition}>
                    {selectedPart.id === 'board' && project.board.startsWith('esp32') && <button aria-label="Simulated Wi-Fi settings" onClick={() => setNetworkOpen(true)}><Wifi size={14}/></button>}
                    {hasComponentInputs(selectedPart.type) && <button aria-label={`Controls for ${selectedPart.id}`} title="Sensor & input controls" onClick={() => setActiveInputPartId(current => current === selectedPart.id ? null : selectedPart.id)}><Sliders size={14} /></button>}
                    <button aria-label={`Rotate ${selectedPart.id}`} title="Rotate 90° (R)" disabled={mutationDisabled || !!dragPreview} onClick={() => void perform('Rotating component', async () => { await command('modify_component', { id: selectedPart.id, rotation: (selectedPart.rotation + 90) % 360 }, true) })}><RotateCw size={14} /></button>
                    <button aria-label={`Duplicate ${selectedPart.id}`} title={selectedIsBoard ? 'The backend supports one project board only' : 'Duplicate component (Ctrl+D)'} disabled={mutationDisabled || !!dragPreview || !!selectedIsBoard} onClick={() => void perform('Duplicating component', async () => { const value = await command('add_component', { type: selectedPart.type, x: selectedPart.x + 30, y: selectedPart.y + 30, rotation: selectedPart.rotation, properties: selectedPart.properties }, true); if (isHardwareProject(value)) { const added = value.components.find(part => !project.components.some(previous => previous.id === part.id)); if (added) setSelected(added.id) } })}><Copy size={14} /></button>
                    <button aria-label={`Delete ${selectedPart.id}`} title={selectedPart.id === 'board' ? 'The project board cannot be removed' : 'Delete component (Del)'} disabled={mutationDisabled || !!dragPreview || selectedPart.id === 'board'} onClick={() => void perform('Removing component', async () => { await command('remove_component', { id: selectedPart.id }, true); setSelected('') })}><Trash2 size={14} /></button>
                    <button aria-label={`Properties for ${selectedPart.id}`} title="Edit properties" onClick={() => { setTab('parts'); requestAnimationFrame(() => { document.querySelector<HTMLElement>('.hw-inspector')?.scrollIntoView({ block: 'nearest' }); document.querySelector<HTMLTextAreaElement>('.hw-inspector textarea')?.focus({ preventScroll: true }) }) }}><Wrench size={14} /></button>
                  </div>}
                </div>
              </div>
            </div>
            <div className="hw-canvas-hint">
              {wireStart ? (
                <><Zap size={12} /> Routing from <b>{wireStart.component}.{wireStart.pin}</b> · Click a target pin or press Esc to cancel <button onClick={() => setWireStart(null)}>Cancel</button></>
              ) : simMode && !results?.running ? (
                <><Play size={12} /> Sim mode locked · Components and wires cannot be moved or edited</>
              ) : results?.running && interactiveParts.length > 0 ? (
                <><Sliders size={12} /> Simulation running (layout locked) · Click any sensor or <b>Inputs ({interactiveParts.length})</b> to adjust live values</>
              ) : hoveredPin ? (
                <><Zap size={12} /> <b>{hoveredPin.component}.{hoveredPin.pin}</b>{activeNet && activeNet.endpoints.size > 1 ? ` · ${activeNet.summary}` : ' · Click to start wire'}</>
              ) : activeNet && activeNet.wireIds.size > 0 ? (
                <><Zap size={12} /> Highlighted net: {activeNet.summary}</>
              ) : (
                <><Zap size={12} /> Drag parts to move · Drag background to pan · Ctrl+Wheel to zoom · Click pins to wire</>
              )}
              <span>{project.board === 'unselected' ? 'No board' : project.board}</span>
            </div>
          </div>
          <section className="hw-schematic-panel" hidden={activeView !== 'schematic'} aria-label="Schematic view">{schematicSlot ?? <div className="hw-schematic-empty"><CircuitBoard size={30} /><h2>Schematic view</h2><p>The schematic renderer is supplied by the host application. Your canonical circuit and connections are unchanged.</p></div>}</section>
          <section className="hw-bench3d-panel" hidden={activeView !== 'bench3d'} aria-label="3D bench view">{activeView === 'bench3d' && (bench3dSlot ?? <div className="hw-schematic-empty"><Box size={30} /><h2>3D bench</h2><p>The 3D renderer is supplied by the host application. Your canonical circuit and connections are unchanged.</p></div>)}</section>
          <section className="hw-bench3d-panel" hidden={activeView !== 'prototype'} aria-label="Physical prototype view">
            {activeView === 'prototype' && <PhysicsPrototypePanel projectId={project?.id ?? null} projectName={project?.name} board={project?.board} onNotice={setNotice} onError={setError} />}
          </section>            {activeInputPart && activeView !== 'schematic' && (
              <SensorControlPanel
                key={`${activeInputPart.id}:${inputResetNonce}`}
                part={activeInputPart}
                interactiveParts={interactiveParts}
                running={Boolean(results?.running)}
                runtime={runtime}
                sessionKeyBindings={sessionKeyBindings}
                onChangeSessionKeyBinding={(partId, key) => {
                  setSessionKeyBindings(prev => {
                    const next = { ...prev }
                    if (key === null) delete next[partId]
                    else next[partId] = key
                    return next
                  })
                }}
                onSelectPart={partId => setActiveInputPartId(partId)}
                onSaveProperties={mutationDisabled ? undefined : (partId, nextProperties) => {
                  void perform('Updating component', async () => {
                    await command('modify_component', { id: partId, properties: nextProperties }, true)
                    setNotice(`Saved initial values for ${partId}.`)
                  })
                }}
                onClose={() => setActiveInputPartId(null)}
              />
            )}

          {activeView === 'bench3d' && (
            <div className="hw-floating-tools" aria-label="3D bench controls">
              {interactiveParts.length > 0 && (
                <button aria-pressed={Boolean(activeInputPart)} className={activeInputPart ? 'hw-inputs-btn-active' : ''} onClick={() => setActiveInputPartId(current => current ? null : interactiveParts[0].id)} title="Open live sensor & component input controls">
                  <Sliders size={14} /><span>Inputs ({interactiveParts.length})</span>
                </button>
              )}
              <button aria-pressed={simMode} className={simMode ? 'hw-sim-mode-active' : ''} onClick={() => setSimMode(value => !value)} title="Toggle simulation mode: locks component & wire editing so you can interact safely">
                <Play size={15} /><span>Sim mode</span>
              </button>
              <span className={results?.running ? 'hw-running' : ''}>{results?.running ? '● Running' : '○ Stopped'}</span>
            </div>
          )}

          {activeView === 'circuit' && <div className="hw-floating-tools" aria-label="Canvas controls"><button aria-label="Pan canvas" aria-pressed={panMode} className={panMode ? 'hw-tool-active' : ''} onClick={() => setPanMode(v => !v)} title="Hand pan tool (or hold Space + drag)"><Hand size={14} /></button>{!canvasLocked && <button aria-label="Snap to grid" aria-pressed={snapToGrid} className={snapToGrid ? 'hw-tool-active' : ''} onClick={() => setSnapToGrid(v => !v)} title="Snap dragged parts to 10px grid (G, or hold Alt to bypass)"><Grid3x3 size={14} /></button>}<i /><button aria-label="Zoom out" onClick={() => setZoom(value => Math.max(.25, Math.round((value - .1) * 100) / 100))}><Minus size={15} /></button><button aria-label="Reset zoom" onClick={() => setZoom(1)}>{Math.round(zoom * 100)}%</button><button aria-label="Zoom in" onClick={() => setZoom(value => Math.min(2.5, Math.round((value + .1) * 100) / 100))}><Plus size={15} /></button><i /><button aria-label="Fit circuit" title="Fit circuit (F)" onClick={fitCanvas}><Maximize size={15} /></button><button aria-label="Reset canvas view" onClick={() => { setZoom(1); canvasViewport.current?.scrollTo({ left: 0, top: 0 }) }}><RefreshCw size={15} /></button>{interactiveParts.length > 0 && <><i /><button aria-pressed={Boolean(activeInputPart)} className={activeInputPart ? 'hw-inputs-btn-active' : ''} onClick={() => setActiveInputPartId(current => current ? null : interactiveParts[0].id)} title="Open live sensor & component input controls"><Sliders size={14} /><span>Inputs ({interactiveParts.length})</span></button></>}<button aria-pressed={simMode} className={simMode ? 'hw-sim-mode-active' : ''} onClick={() => setSimMode(value => !value)} title="Toggle simulation mode: locks component & wire editing so you can interact safely"><Play size={15} /><span>Sim mode</span></button><span className={results?.running ? 'hw-running' : ''}>{results?.running ? '● Running' : '○ Stopped'}</span></div>}
          </div>
          <dialog ref={sketchDialog} className="hw-sketch-dialog" aria-label="Sketch firmware editor" onCancel={() => setSketchOpen(false)} onClose={() => setSketchOpen(false)}><section className="hw-firmware-panel"><div className="hw-panel-heading"><Code2 size={15} /> {project.firmware.filename}<span>{dirty ? 'Unsaved edits' : `Saved · r${project.firmware.revision}`}</span><button aria-label="Close Sketch" onClick={() => setSketchOpen(false)}><X size={16} /></button></div><div className="hw-code-editor"><div aria-hidden="true" className="hw-line-numbers">{source.split('\n').map((_, index) => <div key={index}>{index + 1}</div>)}</div><textarea aria-label="Firmware source" value={source} spellCheck={false} disabled={!!results?.running} onChange={event => { if (sourceRef.current === savedSource.current) draftRevision.current = projectRef.current?.revision ?? null; setSource(event.target.value); sourceRef.current = event.target.value }} onKeyDown={event => { if (event.key === 'Tab') { event.preventDefault(); const start = event.currentTarget.selectionStart; const end = event.currentTarget.selectionEnd; const next = source.slice(0, start) + '  ' + source.slice(end); if (sourceRef.current === savedSource.current) draftRevision.current = projectRef.current?.revision ?? null; setSource(next); sourceRef.current = next; const textarea = event.currentTarget; requestAnimationFrame(() => { textarea.setSelectionRange(start + 2, start + 2) }) } }} /></div><footer className="hw-sketch-footer"><span>Arduino C++ · Canonical server firmware</span><button aria-label="Save sketch" disabled={!!busy || !!results?.running} onClick={() => void perform('Saving firmware', async () => { await saveFirmwareSource(); setSketchOpen(false); setTab('circuit'); setNotice('Firmware saved to the canonical project.') })}><Save size={14} /> Save sketch</button></footer></section></dialog>
          <dialog ref={scopeDialog} className="hw-scope-dialog" aria-label="Oscilloscope" onCancel={() => setScopeOpen(false)} onClose={() => setScopeOpen(false)}><div className="hw-panel-heading"><Waves size={16} /> Oscilloscope<button aria-label="Close Oscilloscope" onClick={() => setScopeOpen(false)}><X size={16} /></button></div>{oscilloscopeSlot ?? <div className="hw-schematic-empty"><Waves size={30} /><h2>Runtime instruments</h2><p>The host application provides the oscilloscope instrument. Real GPIO snapshots are available in Results.</p></div>}</dialog>
          <section className="hw-dock" data-open={consoleOpen} style={{ '--hw-dock': `${layout.dock}px` } as CSSProperties}>{consoleOpen && <div className="hw-resizer hw-resizer-row" data-active={resizing === 'dock'} role="separator" aria-orientation="horizontal" aria-label="Resize console height" onPointerDown={startResize('dock')} />}<nav aria-label="Output panels">{(['compiler', 'serial', 'plotter', 'results', 'tools', 'terminal', 'agent'] as const).map(value => <button key={value} aria-expanded={consoleOpen && dock === value} className={consoleOpen && dock === value ? 'active' : ''} onClick={() => { setDock(value); setConsoleOpen(true) }}>{value === 'agent' ? <Bot size={13} /> : value === 'serial' || value === 'terminal' ? <Terminal size={13} /> : value === 'plotter' ? <Activity size={13} /> : value === 'compiler' ? <Wrench size={13} /> : value === 'results' ? <Zap size={13} /> : <Cpu size={13} />}{value === 'compiler' ? 'Compiler' : value === 'serial' ? 'Serial monitor' : value === 'plotter' ? 'Serial plotter' : value === 'results' ? 'Results' : value === 'tools' ? 'Tools' : value === 'agent' ? 'Agent' : 'Terminal'}</button>)}<span className="hw-dock-status">{busy && <LoaderCircle size={12} className="hw-spin" />}{busy || compiler?.status?.replaceAll('_', ' ') || 'Not compiled'}</span><button className="hw-console-collapse" aria-label={consoleOpen ? 'Collapse console' : 'Expand console'} aria-expanded={consoleOpen} onClick={() => setConsoleOpen(!consoleOpen)}><ChevronDown size={14} /></button></nav>
            {consoleOpen && dock === 'compiler' && <div className="hw-dock-body"><div className="hw-output-actions"><button disabled={!!busy} onClick={() => void perform('Reading compiler errors', async () => { setCompiler(await command('read_compiler_errors') as CompilerResult) })}><RefreshCw size={12} /> Read diagnostics</button>{compiler?.artifact?.url && <a href={compiler.artifact.url} download>Download HEX</a>}</div><pre>{compiler ? [compiler.stdout, compiler.stderr, ...(compiler.errors ?? []).map(value => typeof value === 'string' ? value : JSON.stringify(value))].filter(Boolean).join('\n') || compiler.status : 'Ready when you are. Compile your sketch to create real Arduino firmware.\nCompilation does not start the simulator.'}</pre></div>}
            {consoleOpen && dock === 'serial' && <div className="hw-dock-body"><pre aria-label="Serial output">{results?.serial || 'No serial output yet. Your sketch must call Serial.begin() and Serial.print().'}</pre><form className="hw-serial-send" onSubmit={event => { event.preventDefault(); try { runtime?.sendSerial(serialInput + '\n'); setSerialInput('') } catch (error) { setError((error as Error).message) } }}><input aria-label="Serial input" value={serialInput} placeholder="Send to UART…" onChange={event => setSerialInput(event.target.value)} /><button disabled={!results?.running || !serialInput}>Send</button></form></div>}
            {consoleOpen && dock === 'plotter' && <div className="hw-dock-body"><SerialPlotter serial={results?.serial ?? ''} running={Boolean(results?.running)} onSendSerial={line => { try { runtime?.sendSerial(line + '\n') } catch (err) { setError((err as Error).message) } }} /></div>}
            {consoleOpen && dock === 'results' && <div className="hw-dock-body"><div className="hw-output-actions"><button disabled={!!busy || (!remoteSimulation && connection !== 'Connected')} onClick={() => void perform('Reading simulation results', async () => { const value = await command('read_simulation_results'); setResults(remoteSimulation && projectRef.current ? remoteRuntimeResults(value, projectRef.current.board) : value as RuntimeResults) })}><RefreshCw size={12} /> Read runtime</button><button onClick={() => void copyDiagnostics()} title="Copy the runtime's own event log for a bug report"><Copy size={12} /> Copy diagnostics</button><span>{remoteSimulation ? `Remote QEMU · ${results?.state ?? 'stopped'}` : `${results?.cycles.toLocaleString() ?? '0'} cycles · ${(results?.simulated_ms ?? 0).toFixed(1)} ms simulated`}</span></div><div className="hw-pin-results">{Object.entries(results?.pins ?? {}).map(([pin, value]) => <span key={pin} data-level={value.level === true ? 'high' : value.level === false ? 'low' : 'floating'}>{pin}<b>{value.level === null ? '—' : value.level ? 'HIGH' : 'LOW'}</b></span>)}</div><p className="hw-runtime-limit">{results?.limitations.join(' ') ?? 'Real Velxio board CPU / UART / GPIO. Runtime-specific peripheral support is reported after simulation starts. No analog-current measurements are claimed.'}</p>{results?.support_warnings?.map(warning => <p className="hw-runtime-limit" key={warning}>{warning}</p>)}</div>}
            {consoleOpen && dock === 'tools' && <div className="hw-dock-body"><div className="hw-manual-tools"><button disabled={!!busy} onClick={() => void perform('Reading project', async () => { const value = await command('read_project'); setToolOutput(JSON.stringify(value, null, 2)) })}>Read project</button><button disabled={!!busy} onClick={() => void perform('Reading firmware', async () => { const value = await command('read_firmware') as Firmware; setToolOutput(JSON.stringify(value, null, 2)) })}>Read firmware</button><button disabled={!!busy || !!results?.running} onClick={() => void perform('Generating firmware', async () => { await saveFirmwareSource(); const current = projectRef.current!; const next = await hardwareApi.command<HardwareProject>(current, 'generate_firmware', { source: compileSource?.source ?? current.firmware.source, expected_revision: current.revision }); acceptProject(next, true); setNotice('Current editor source stored through generate_firmware.') })}>Generate from editor</button><button disabled={!!busy} onClick={() => void perform('Searching components', async () => { const value = await command('search_components', { query, limit: 50 }); setToolOutput(JSON.stringify(value, null, 2)) })}>Search catalog</button></div><form className="hw-calculator" onSubmit={event => { event.preventDefault(); void perform('Calculating', async () => { const value = await command('calculator', { expression }); setToolOutput(JSON.stringify(value, null, 2)) }) }}><input aria-label="Calculator expression" value={expression} onChange={event => setExpression(event.target.value)} placeholder="(5 - 2) / 0.02" /><button disabled={!!busy || !expression}>Calculate</button></form><pre aria-label="Tool result">{toolOutput || 'All manual tools use the same canonical backend service as the agent.'}</pre></div>}
            {projectId && <SimpleTerminal key={projectId} projectId={projectId} sessionId={terminalSessionId} active={consoleOpen && dock === 'terminal'} />}
            <AgentDock projectId={projectId} active={consoleOpen && dock === 'agent'} />
          </section>
        </section>
        <aside className="hw-file-panel" hidden={!embedded && !layout.filesOpen}>
          <div className="hw-panel-heading">{filePanelHeaderSlot ?? <><FolderOpen size={15} /> File viewer</>}<button type="button" aria-label="Close file viewer" title="Close file viewer" onClick={() => setLayout(previous => ({ ...previous, filesOpen: false }))}><X size={12} /></button></div>
          <div className="hw-file-panel-body">{fileViewerSlot}</div>
        </aside>
      </div>
      {configOpen && <FirmwareConfigDialog projectId={project.id} fields={configFields} onClose={() => setConfigOpen(false)} onSubmit={submitConfiguredCompile} />}
      {networkOpen && <EspNetworkDialog projectId={project.id} board={project.board} running={!!results?.running} onClose={() => setNetworkOpen(false)}/>}
      {flashOpen && <BoardFlashDialog project={project} dirty={dirty} running={!!results?.running} onClose={() => setFlashOpen(false)}/>}
      <footer className="hw-statusbar"><span className={connection === 'Connected' || remoteSimulation ? 'hw-connected' : ''}><i />Runtime: {remoteSimulation ? 'Remote QEMU' : connection}</span>{!remoteSimulation && connection !== 'Connected' && <button onClick={reconnectRuntime} disabled={!!busy}>Reconnect</button>}<span>Project r{project.revision}</span><span>{dirty ? 'Editor has unsaved changes' : 'Server saved'}</span><button className="hw-connect-board" disabled={!!busy || project.board === 'unselected' || project.board.startsWith('raspberry-pi-') || project.board === 'pi-pico' || project.board === 'pi-pico-w'} onClick={() => setFlashOpen(true)}><Cable size={13}/>Connect board &amp; flash</button><span className="hw-status-engine">Velxio · AVR8 · Open source</span></footer>
    </>}
  </main>
}
