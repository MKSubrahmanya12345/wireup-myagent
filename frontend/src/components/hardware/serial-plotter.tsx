import { useMemo, useRef, useState } from 'react'
import { Pause, Play, Trash2 } from 'lucide-react'
import { PLOTTER_PALETTE, parseSerialPlotterBuffer } from '../../lib/serial-plotter'

export interface SerialPlotterProps {
  serial: string
  running: boolean
  onSendSerial?: (line: string) => void
}

const SVG_WIDTH = 760
const SVG_HEIGHT = 152
const PAD_LEFT = 54
const PAD_RIGHT = 12
const PAD_TOP = 10
const PAD_BOTTOM = 16

function formatTick(v: number): string {
  if (!Number.isFinite(v)) return '0'
  const abs = Math.abs(v)
  if (abs >= 1000) return v.toFixed(0)
  if (abs >= 10) return v.toFixed(1)
  if (abs === 0) return '0'
  return v.toFixed(2)
}

export function SerialPlotter({ serial, running, onSendSerial }: SerialPlotterProps) {
  const [paused, setPaused] = useState(false)
  const [frozenSerial, setFrozenSerial] = useState('')
  const [clearOffset, setClearOffset] = useState(0)
  const [hiddenChannels, setHiddenChannels] = useState<Record<string, boolean>>({})
  const [hoverIdx, setHoverIdx] = useState<number | null>(null)
  const [txInput, setTxInput] = useState('')
  const svgRef = useRef<SVGSVGElement | null>(null)

  const activeSerial = paused ? frozenSerial : serial
  const effectiveOffset = activeSerial.length < clearOffset ? 0 : clearOffset
  const sliced = useMemo(() => activeSerial.slice(effectiveOffset), [activeSerial, effectiveOffset])
  const parsed = useMemo(() => parseSerialPlotterBuffer(sliced, 220), [sliced])

  const visibleChannels = parsed.channels.filter(ch => !hiddenChannels[ch])

  const { yMin, yMax } = useMemo(() => {
    let min = Infinity
    let max = -Infinity
    for (const ch of visibleChannels) {
      const st = parsed.stats[ch]
      if (!st) continue
      if (st.min < min) min = st.min
      if (st.max > max) max = st.max
    }
    if (!Number.isFinite(min) || !Number.isFinite(max)) return { yMin: 0, yMax: 100 }
    if (min === max) {
      const pad = Math.max(Math.abs(min) * 0.1, 1)
      return { yMin: min - pad, yMax: max + pad }
    }
    const margin = (max - min) * 0.08
    return { yMin: min - margin, yMax: max + margin }
  }, [parsed.stats, visibleChannels])

  const plotW = SVG_WIDTH - PAD_LEFT - PAD_RIGHT
  const plotH = SVG_HEIGHT - PAD_TOP - PAD_BOTTOM
  const count = parsed.samples.length

  const xFor = (idx: number) =>
    count <= 1 ? PAD_LEFT + plotW : PAD_LEFT + (idx / (count - 1)) * plotW
  const yFor = (val: number) =>
    PAD_TOP + (1 - (val - yMin) / Math.max(1e-9, yMax - yMin)) * plotH

  const togglePause = () => {
    if (!paused) {
      setFrozenSerial(serial)
      setPaused(true)
    } else {
      setPaused(false)
    }
  }

  const handleClear = () => {
    const base = paused ? frozenSerial.length : serial.length
    setClearOffset(base)
    setHoverIdx(null)
  }

  const hoveredSample =
    hoverIdx !== null && hoverIdx >= 0 && hoverIdx < count ? parsed.samples[hoverIdx] : null

  return (
    <div className="hw-plotter">
      <div className="hw-plotter-toolbar">
        <div className="hw-plotter-channels" role="group" aria-label="Plotter channels">
          {parsed.channels.length === 0 ? (
            <span className="hw-plotter-empty-hint">
              Waiting for numeric UART lines (e.g. <code>Serial.println(&quot;temp:25.4,hum:50&quot;)</code> or <code>Serial.println(analogRead(A0))</code>)
            </span>
          ) : (
            parsed.channels.map((ch, idx) => {
              const color = PLOTTER_PALETTE[idx % PLOTTER_PALETTE.length]
              const hidden = Boolean(hiddenChannels[ch])
              const st = parsed.stats[ch]
              const shownVal =
                hoveredSample && ch in hoveredSample.values ? hoveredSample.values[ch] : st?.latest
              return (
                <button
                  key={ch}
                  type="button"
                  aria-pressed={!hidden}
                  className={`hw-plotter-pill ${hidden ? 'is-muted' : ''}`}
                  onClick={() => setHiddenChannels(prev => ({ ...prev, [ch]: !prev[ch] }))}
                  title={`Click to ${hidden ? 'show' : 'hide'} ${ch} (min ${formatTick(st?.min ?? 0)}, max ${formatTick(st?.max ?? 0)})`}
                >
                  <i style={{ background: color }} />
                  <span>{ch}</span>
                  {shownVal !== undefined && <b>{formatTick(shownVal)}</b>}
                </button>
              )
            })
          )}
        </div>
        <div className="hw-plotter-actions">
          <button
            type="button"
            onClick={togglePause}
            aria-pressed={paused}
            title={paused ? 'Resume live plotting' : 'Freeze chart'}
          >
            {paused ? <Play size={11} /> : <Pause size={11} />}
            <span>{paused ? 'Resume' : 'Pause'}</span>
          </button>
          <button type="button" onClick={handleClear} title="Clear plotted samples">
            <Trash2 size={11} />
            <span>Clear</span>
          </button>
        </div>
      </div>

      <div className="hw-plotter-stage">
        <svg
          ref={svgRef}
          className="hw-plotter-svg"
          viewBox={`0 0 ${SVG_WIDTH} ${SVG_HEIGHT}`}
          preserveAspectRatio="none"
          aria-label="Serial plotter chart"
          onMouseMove={event => {
            if (count === 0 || !svgRef.current) return
            const rect = svgRef.current.getBoundingClientRect()
            const relX = ((event.clientX - rect.left) / Math.max(1, rect.width)) * SVG_WIDTH
            const clamped = Math.max(PAD_LEFT, Math.min(PAD_LEFT + plotW, relX))
            const idx = count <= 1 ? 0 : Math.round(((clamped - PAD_LEFT) / plotW) * (count - 1))
            setHoverIdx(Math.max(0, Math.min(count - 1, idx)))
          }}
          onMouseLeave={() => setHoverIdx(null)}
        >
          {/* Horizontal gridlines & Y ticks */}
          {[0, 0.5, 1].map(frac => {
            const val = yMin + (yMax - yMin) * (1 - frac)
            const y = PAD_TOP + frac * plotH
            return (
              <g key={frac}>
                <line
                  x1={PAD_LEFT}
                  x2={SVG_WIDTH - PAD_RIGHT}
                  y1={y}
                  y2={y}
                  stroke="#282d38"
                  strokeDasharray={frac === 0.5 ? '3 3' : undefined}
                  strokeWidth="1"
                />
                <text
                  x={PAD_LEFT - 6}
                  y={y + 3}
                  textAnchor="end"
                  fill="#868d9b"
                  fontSize="9"
                  fontFamily="Consolas, monospace"
                >
                  {formatTick(val)}
                </text>
              </g>
            )
          })}

          {/* Channel polylines */}
          {parsed.channels.map((ch, idx) => {
            if (hiddenChannels[ch]) return null
            const color = PLOTTER_PALETTE[idx % PLOTTER_PALETTE.length]
            const pts: string[] = []
            for (let i = 0; i < count; i++) {
              const v = parsed.samples[i].values[ch]
              if (v === undefined) continue
              pts.push(`${xFor(i).toFixed(1)},${yFor(v).toFixed(1)}`)
            }
            if (!pts.length) return null
            return (
              <polyline
                key={ch}
                fill="none"
                stroke={color}
                strokeWidth="1.75"
                strokeLinejoin="round"
                strokeLinecap="round"
                points={pts.join(' ')}
              />
            )
          })}

          {/* Hover crosshair */}
          {hoveredSample && hoverIdx !== null && (
            <g pointerEvents="none">
              <line
                x1={xFor(hoverIdx)}
                x2={xFor(hoverIdx)}
                y1={PAD_TOP}
                y2={PAD_TOP + plotH}
                stroke="#93c5fd88"
                strokeWidth="1"
                strokeDasharray="2 2"
              />
              {parsed.channels.map((ch, idx) => {
                if (hiddenChannels[ch]) return null
                const v = hoveredSample.values[ch]
                if (v === undefined) return null
                return (
                  <circle
                    key={ch}
                    cx={xFor(hoverIdx)}
                    cy={yFor(v)}
                    r="3.2"
                    fill={PLOTTER_PALETTE[idx % PLOTTER_PALETTE.length]}
                    stroke="#0f1116"
                    strokeWidth="1.2"
                  />
                )
              })}
            </g>
          )}
        </svg>
      </div>

      {onSendSerial && (
        <form
          className="hw-serial-send"
          onSubmit={event => {
            event.preventDefault()
            if (!txInput) return
            onSendSerial(txInput)
            setTxInput('')
          }}
        >
          <input
            aria-label="Plotter serial input"
            value={txInput}
            placeholder="Send command to UART…"
            onChange={event => setTxInput(event.target.value)}
          />
          <button disabled={!running || !txInput}>Send</button>
        </form>
      )}
    </div>
  )
}
