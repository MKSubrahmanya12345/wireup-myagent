/**
 * Pure circuit-canvas geometry, snap-to-grid, and electrical net-highlighting helpers.
 * Free of DOM/Vite globals so Node unit tests can exercise all graph & coordinate math.
 */

export interface CanvasEndpoint {
  component: string
  pin: string
}

export interface CanvasWire {
  id: string
  from: CanvasEndpoint
  to: CanvasEndpoint
  color?: string
}

export interface CanvasPartLike {
  id: string
  type: string
  x: number
  y: number
  rotation?: number
}

export function endpointKey(endpoint: CanvasEndpoint): string {
  return `${endpoint.component}:${endpoint.pin}`
}

/**
 * Breadboard internal strip group for a pin name (if `partType` is a breadboard).
 * Matches standard 5-tie-point terminal strips (`1a..1e`, `1f..1j`) and power rails
 * (`tp1..tp60`, `tn1..tn60`, `bp1..bp60`, `bn1..bn60`).
 */
export function breadboardStripGroup(partType: string, pin: string): string | null {
  if (!partType.startsWith('breadboard')) return null
  const railMatch = /^(tp|tn|bp|bn)\d+$/i.exec(pin)
  if (railMatch) return `rail:${railMatch[1].toLowerCase()}`
  const stripMatch = /^(\d+)([a-j])$/i.exec(pin)
  if (stripMatch) {
    const col = stripMatch[1]
    const row = stripMatch[2].toLowerCase()
    const bank = row <= 'e' ? 'top' : 'bot'
    return `strip:${col}:${bank}`
  }
  return null
}

export interface HighlightedNet {
  wireIds: Set<string>
  endpoints: Set<string>
  summary: string
}

/**
 * Trace all wires and component pins electrically connected to `seed` through
 * wires and breadboard strips.
 */
export function traceHighlightedNet(
  parts: ReadonlyArray<CanvasPartLike>,
  wires: ReadonlyArray<CanvasWire>,
  seed: { kind: 'pin'; endpoint: CanvasEndpoint } | { kind: 'wire'; wireId: string },
): HighlightedNet {
  const partTypeById = new Map<string, string>()
  for (const part of parts) partTypeById.set(part.id, part.type)

  // Adjacency: node key -> neighbor node keys, plus wire membership
  const adj = new Map<string, Set<string>>()
  const link = (a: string, b: string) => {
    let sa = adj.get(a)
    if (!sa) {
      sa = new Set()
      adj.set(a, sa)
    }
    sa.add(b)
    let sb = adj.get(b)
    if (!sb) {
      sb = new Set()
      adj.set(b, sb)
    }
    sb.add(a)
  }

  for (const wire of wires) {
    const kFrom = endpointKey(wire.from)
    const kTo = endpointKey(wire.to)
    link(kFrom, kTo)
    for (const ep of [wire.from, wire.to]) {
      const pType = partTypeById.get(ep.component) ?? ''
      const strip = breadboardStripGroup(pType, ep.pin)
      if (strip) {
        link(endpointKey(ep), `bb:${ep.component}:${strip}`)
      }
      // Arduino GND.1 / GND.2 / GND.3 internal board ground equivalence
      if (ep.component === 'board' && /^GND(?:\.\d+)?$/i.test(ep.pin)) {
        link(endpointKey(ep), 'board:__GND_BUS__')
      }
    }
  }

  const visited = new Set<string>()
  const queue: string[] = []
  if (seed.kind === 'pin') {
    const start = endpointKey(seed.endpoint)
    visited.add(start)
    queue.push(start)
  } else {
    const target = wires.find(w => w.id === seed.wireId)
    if (target) {
      for (const k of [endpointKey(target.from), endpointKey(target.to)]) {
        if (!visited.has(k)) {
          visited.add(k)
          queue.push(k)
        }
      }
    }
  }

  while (queue.length > 0) {
    const cur = queue.shift()!
    for (const next of adj.get(cur) ?? []) {
      if (!visited.has(next)) {
        visited.add(next)
        queue.push(next)
      }
    }
  }

  const endpoints = new Set<string>()
  for (const key of visited) {
    if (!key.startsWith('bb:') && key !== 'board:__GND_BUS__') {
      endpoints.add(key)
    }
  }

  const wireIds = new Set<string>()
  for (const wire of wires) {
    if (endpoints.has(endpointKey(wire.from)) || endpoints.has(endpointKey(wire.to))) {
      wireIds.add(wire.id)
    }
  }

  const sortedPins = [...endpoints].sort()
  const railHint = sortedPins.find(k => /:5V$/i.test(k))
    ? '5V net'
    : sortedPins.find(k => /:3(?:\.3)?V3?$/i.test(k))
      ? '3.3V net'
      : sortedPins.find(k => /:GND(?:\.\d+)?$/i.test(k))
        ? 'GND net'
        : sortedPins[0]?.replace(':', '.') ?? 'Net'

  return {
    wireIds,
    endpoints,
    summary: `${railHint} · ${endpoints.size} pin${endpoints.size === 1 ? '' : 's'}`,
  }
}

export function snapCoordinate(value: number, gridSize: number, enabled: boolean): number {
  if (!enabled || gridSize <= 1) return Math.round(value)
  return Math.round(value / gridSize) * gridSize
}

export function computeWorldSize(
  parts: ReadonlyArray<{ x: number; y: number }>,
  minWidth = 1800,
  minHeight = 1200,
): { width: number; height: number } {
  let maxX = 0
  let maxY = 0
  for (const part of parts) {
    if (Number.isFinite(part.x) && part.x > maxX) maxX = part.x
    if (Number.isFinite(part.y) && part.y > maxY) maxY = part.y
  }
  return {
    width: Math.max(minWidth, Math.ceil((maxX + 540) / 100) * 100),
    height: Math.max(minHeight, Math.ceil((maxY + 420) / 100) * 100),
  }
}

/**
 * Compute zoom around a viewport-local focal point `(clientOffsetX, clientOffsetY)` so
 * the world coordinate underneath the cursor stays pinned during Ctrl/Cmd + Wheel zoom.
 */
export function zoomAroundPoint(params: {
  currentZoom: number
  nextZoom: number
  scrollLeft: number
  scrollTop: number
  offsetX: number
  offsetY: number
}): { zoom: number; scrollLeft: number; scrollTop: number } {
  const { currentZoom, nextZoom, scrollLeft, scrollTop, offsetX, offsetY } = params
  const worldX = (scrollLeft + offsetX) / currentZoom
  const worldY = (scrollTop + offsetY) / currentZoom
  return {
    zoom: nextZoom,
    scrollLeft: Math.max(0, worldX * nextZoom - offsetX),
    scrollTop: Math.max(0, worldY * nextZoom - offsetY),
  }
}
