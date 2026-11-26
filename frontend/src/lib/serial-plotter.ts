/**
 * Real-time Arduino Serial Plotter parser.
 *
 * Supports all standard Arduino IDE / Wokwi Serial Plotter line formats:
 *   1. Labeled pairs: `temp:25.4,hum:60.1` or `ax:0.12 ay:-0.04 az:0.98` or `TEMP=36.5`
 *   2. Unlabeled CSV / whitespace numeric rows: `512` or `25.4, 60.1, 1013.25`
 *   3. Mixed log text with embedded `key:number` / `key=number` telemetry tokens
 *
 * Pure non-numeric status lines (`BOOT OK`, `Initializing...`) are ignored cleanly.
 */

export interface PlotterSample {
  index: number
  values: Record<string, number>
}

export interface PlotterChannelStats {
  min: number
  max: number
  latest: number
}

export interface ParsedSerialPlot {
  channels: string[]
  samples: PlotterSample[]
  stats: Record<string, PlotterChannelStats>
}

export const PLOTTER_PALETTE: ReadonlyArray<string> = [
  '#4ade80', // emerald
  '#60a5fa', // sky blue
  '#f59e0b', // amber
  '#f472b6', // pink
  '#a78bfa', // violet
  '#2dd4bf', // teal
  '#fb7185', // rose
  '#facc15', // yellow
]

const LABELED_TOKEN_RE = /([A-Za-z_][A-Za-z0-9_.\-/]{0,23})\s*[:=]\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)/g
const PLAIN_NUMBER_RE = /^[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?$/

export function parseSerialPlotLine(rawLine: string): Record<string, number> | null {
  const line = rawLine.trim()
  if (!line) return null

  // 1. Check for labeled key:value or key=value pairs anywhere on the line
  const labeled: Record<string, number> = {}
  let foundLabeled = false
  LABELED_TOKEN_RE.lastIndex = 0
  let match: RegExpExecArray | null
  while ((match = LABELED_TOKEN_RE.exec(line)) !== null) {
    const num = Number(match[2])
    if (Number.isFinite(num)) {
      labeled[match[1]] = num
      foundLabeled = true
    }
  }
  if (foundLabeled) return labeled

  // 2. Check if the entire line is comma/tab/space-separated plain numbers
  const parts = line.split(/[\s,;]+/).filter(Boolean)
  if (!parts.length || parts.length > 12) return null
  const numbers: number[] = []
  for (const token of parts) {
    if (!PLAIN_NUMBER_RE.test(token)) return null
    const num = Number(token)
    if (!Number.isFinite(num)) return null
    numbers.push(num)
  }

  const out: Record<string, number> = {}
  for (let i = 0; i < numbers.length; i++) {
    out[numbers.length === 1 ? 'value' : `ch${i + 1}`] = numbers[i]
  }
  return out
}

export function parseSerialPlotterBuffer(serial: string, maxSamples = 240): ParsedSerialPlot {
  if (!serial) return { channels: [], samples: [], stats: {} }

  // Ignore any incomplete trailing line that hasn't received '\n' yet so partial numbers don't spike
  const lastNewline = serial.lastIndexOf('\n')
  const completeText = lastNewline >= 0 ? serial.slice(0, lastNewline) : ''
  if (!completeText) return { channels: [], samples: [], stats: {} }

  const rawLines = completeText.split(/\r?\n/)
  // Scan only recent lines to stay O(maxSamples) even on 64KB buffers
  const tailLines = rawLines.slice(-Math.max(maxSamples * 3, 300))

  const channelSet = new Set<string>()
  const parsedRows: Array<Record<string, number>> = []

  for (const line of tailLines) {
    const values = parseSerialPlotLine(line)
    if (!values) continue
    parsedRows.push(values)
    for (const key of Object.keys(values)) channelSet.add(key)
  }

  const windowed = parsedRows.slice(-maxSamples)
  const channels = [...channelSet]
  const stats: Record<string, PlotterChannelStats> = {}
  const samples: PlotterSample[] = windowed.map((values, idx) => {
    for (const [k, v] of Object.entries(values)) {
      const existing = stats[k]
      if (!existing) {
        stats[k] = { min: v, max: v, latest: v }
      } else {
        if (v < existing.min) existing.min = v
        if (v > existing.max) existing.max = v
        existing.latest = v
      }
    }
    return { index: idx, values }
  })

  // Filter out channels that scrolled completely out of the active window
  const activeChannels = channels.filter(ch => ch in stats)
  return { channels: activeChannels, samples, stats }
}
