import type { EspWifiPacketSummary } from './espPackets'

export type EspWifiAuth = 'wpa2-wpa3' | 'wpa3-sae' | 'wpa2-psk' | 'open'
export type EspWifiSaePwe = 'both' | 'h2e' | 'hunt-and-peck'

/** Simulator-only access-point settings. Never persist these with firmware or telemetry. */
export type EspNetworkSettings = {
  ssid: string
  password: string
  auth: EspWifiAuth
  saePwe: EspWifiSaePwe
}

const DEFAULT_SETTINGS: EspNetworkSettings = {
  ssid: 'myssid',
  password: 'mypassword',
  auth: 'wpa2-psk',
  saePwe: 'both',
}
const settings = new Map<string, EspNetworkSettings>()
const AUTH_MODES = new Set<EspWifiAuth>(['wpa2-wpa3', 'wpa3-sae', 'wpa2-psk', 'open'])
const SAE_PWE_MODES = new Set<EspWifiSaePwe>(['both', 'h2e', 'hunt-and-peck'])

export type EspBridgeRelay = 'unknown' | 'online' | 'offline'
export type EspBridgeLink = 'disconnected' | 'connecting' | 'connected' | 'error'
export type EspBridgeStatus = {
  enabled: boolean
  relay: EspBridgeRelay
  link: EspBridgeLink
  message: string
}
type EspBridgeRuntimeStatus = Omit<EspBridgeStatus, 'enabled'>

const BRIDGE_STORAGE_KEY = 'wireup.esp-network-bridge.enabled.v1'
const BRIDGE_PREFERENCE_EVENT = 'wireup-esp-bridge-preference'
const bridgeStatuses = new Map<string, EspBridgeRuntimeStatus>()
const bridgeStatusListeners = new Map<string, Set<(status: EspBridgeStatus) => void>>()

function readBridgePreferences(): Record<string, boolean> {
  if (typeof localStorage === 'undefined') return {}
  try {
    const value: unknown = JSON.parse(localStorage.getItem(BRIDGE_STORAGE_KEY) || '{}')
    return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, boolean> : {}
  } catch {
    return {}
  }
}

/** Optional host-network bridge preference, scoped per project and persisted locally. */
export function getEspBridgeEnabled(projectId: string): boolean {
  return readBridgePreferences()[projectId] === true
}

export function setEspBridgeEnabled(projectId: string, enabled: boolean): boolean {
  if (!projectId.trim()) throw new Error('A project is required for bridge settings.')
  const preferences = readBridgePreferences()
  if (enabled) preferences[projectId] = true
  else delete preferences[projectId]
  try {
    localStorage.setItem(BRIDGE_STORAGE_KEY, JSON.stringify(preferences))
  } catch {
    // Keep the in-session map usable even if storage is blocked.
  }
  if (typeof window !== 'undefined') window.dispatchEvent(new CustomEvent(BRIDGE_PREFERENCE_EVENT, { detail: projectId }))
  emitEspBridgeStatus(projectId)
  return enabled
}

export function subscribeEspBridgePreference(listener: (projectId?: string) => void): () => void {
  if (typeof window === 'undefined') return () => {}
  const handler = (event: Event) => listener((event as CustomEvent<string>).detail)
  window.addEventListener(BRIDGE_PREFERENCE_EVENT, handler)
  return () => window.removeEventListener(BRIDGE_PREFERENCE_EVENT, handler)
}

function defaultBridgeStatus(): EspBridgeRuntimeStatus {
  return { relay: 'unknown', link: 'disconnected', message: '' }
}

export function getEspBridgeStatus(projectId: string): EspBridgeStatus {
  return { enabled: getEspBridgeEnabled(projectId), ...(bridgeStatuses.get(projectId) ?? defaultBridgeStatus()) }
}

function emitEspBridgeStatus(projectId: string): void {
  const snapshot = getEspBridgeStatus(projectId)
  for (const listener of bridgeStatusListeners.get(projectId) ?? []) {
    try { listener(snapshot) } catch { /* an inspector must not interrupt the emulator */ }
  }
}

export function setEspBridgeStatus(projectId: string, patch: Partial<EspBridgeRuntimeStatus>): EspBridgeStatus {
  const next = { ...(bridgeStatuses.get(projectId) ?? defaultBridgeStatus()), ...patch }
  bridgeStatuses.set(projectId, next)
  emitEspBridgeStatus(projectId)
  return getEspBridgeStatus(projectId)
}

export function subscribeEspBridgeStatus(projectId: string, listener: (status: EspBridgeStatus) => void): () => void {
  const listeners = bridgeStatusListeners.get(projectId) ?? new Set()
  listeners.add(listener)
  bridgeStatusListeners.set(projectId, listeners)
  listener(getEspBridgeStatus(projectId))
  return () => {
    listeners.delete(listener)
    if (!listeners.size) bridgeStatusListeners.delete(projectId)
  }
}

export function getEspNetwork(projectId: string): EspNetworkSettings {
  const value = settings.get(projectId)
  return value ? { ...value } : { ...DEFAULT_SETTINGS }
}

export function validateEspNetwork(next: EspNetworkSettings): EspNetworkSettings {
  if (!next || typeof next !== 'object') throw new Error('Wi-Fi settings are required.')
  if (typeof next.ssid !== 'string' || !next.ssid.trim() || next.ssid.includes('\0')) throw new Error('SSID must contain 1–32 UTF-8 bytes.')
  const ssid = next.ssid.trim()
  if (new TextEncoder().encode(ssid).length > 32) throw new Error('SSID must contain 1–32 UTF-8 bytes.')
  if (typeof next.password !== 'string' || next.password.includes('\0')) throw new Error('Wi-Fi password contains an invalid character.')
  if (!AUTH_MODES.has(next.auth)) throw new Error('Choose a supported simulated Wi-Fi security mode.')
  if (!SAE_PWE_MODES.has(next.saePwe)) throw new Error('Choose a supported WPA3 SAE password-element mode.')

  const passwordBytes = new TextEncoder().encode(next.password).length
  if (next.auth === 'open') {
    if (next.password.length) throw new Error('Open Wi-Fi must not have a password.')
  } else if (passwordBytes < 8 || passwordBytes > 63) {
    throw new Error('WPA Wi-Fi passwords must contain 8–63 UTF-8 bytes.')
  }
  return { ssid, password: next.password, auth: next.auth, saePwe: next.saePwe }
}

export function setEspNetwork(projectId: string, next: EspNetworkSettings): EspNetworkSettings {
  if (!projectId.trim()) throw new Error('A project is required for simulated Wi-Fi settings.')
  const validated = validateEspNetwork(next)
  settings.set(projectId, validated)
  return { ...validated }
}

export function clearEspNetwork(projectId: string): void {
  settings.delete(projectId)
  resetEspNetworkEvents(projectId)
}

export type EspNetworkSnapshot = {
  txPackets: number
  rxPackets: number
  droppedPackets: number
  recentPackets: EspWifiPacketSummary[]
}

const EVENT_HISTORY_LIMIT = 40
const networkEvents = new Map<string, EspNetworkSnapshot>()
const networkListeners = new Map<string, Set<(snapshot: EspNetworkSnapshot) => void>>()

function emptySnapshot(): EspNetworkSnapshot {
  return { txPackets: 0, rxPackets: 0, droppedPackets: 0, recentPackets: [] }
}

export function getEspNetworkSnapshot(projectId: string): EspNetworkSnapshot {
  const snapshot = networkEvents.get(projectId) ?? emptySnapshot()
  return { ...snapshot, recentPackets: snapshot.recentPackets.map(packet => ({ ...packet })) }
}

export function subscribeEspNetwork(projectId: string, listener: (snapshot: EspNetworkSnapshot) => void): () => void {
  const listeners = networkListeners.get(projectId) ?? new Set()
  listeners.add(listener)
  networkListeners.set(projectId, listeners)
  listener(getEspNetworkSnapshot(projectId))
  return () => {
    listeners.delete(listener)
    if (!listeners.size) networkListeners.delete(projectId)
  }
}

export function recordEspWifiPacket(projectId: string, packet: EspWifiPacketSummary): void {
  recordEspWifiPacketBatch(projectId, [packet])
}

export function recordEspWifiPacketBatch(projectId: string, packets: EspWifiPacketSummary[]): void {
  if (!packets.length) return
  const previous = networkEvents.get(projectId) ?? emptySnapshot()
  const next: EspNetworkSnapshot = {
    txPackets: previous.txPackets + packets.filter(packet => packet.direction === 'tx').length,
    rxPackets: previous.rxPackets + packets.filter(packet => packet.direction === 'rx').length,
    droppedPackets: previous.droppedPackets,
    recentPackets: [...packets].reverse().concat(previous.recentPackets).slice(0, EVENT_HISTORY_LIMIT),
  }
  networkEvents.set(projectId, next)
  for (const listener of networkListeners.get(projectId) ?? []) {
    try { listener(getEspNetworkSnapshot(projectId)) } catch { /* an inspector must not interrupt the emulator */ }
  }
}

export function recordEspWifiPacketsDropped(projectId: string, count = 1): void {
  const previous = networkEvents.get(projectId) ?? emptySnapshot()
  const next = { ...previous, droppedPackets: previous.droppedPackets + Math.max(0, Math.trunc(count)) }
  networkEvents.set(projectId, next)
  for (const listener of networkListeners.get(projectId) ?? []) {
    try { listener(getEspNetworkSnapshot(projectId)) } catch { /* an inspector must not interrupt the emulator */ }
  }
}

export function resetEspNetworkEvents(projectId: string): void {
  networkEvents.delete(projectId)
  for (const listener of networkListeners.get(projectId) ?? []) {
    try { listener(emptySnapshot()) } catch { /* an inspector must not interrupt the emulator */ }
  }
}
