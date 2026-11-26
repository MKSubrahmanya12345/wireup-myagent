import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { RotateCcw, Sliders, X } from 'lucide-react'
import type { HardwareComponent } from '../../lib/hardware'
import type { HardwareRuntime } from '../../hardware/runtime'
import {
  LOG_SLIDER_STEPS,
  formatBoundKeyLabel,
  formatControlNumber,
  getComponentInputDef,
  isModifierKey,
  logSliderToValue,
  logValueToSlider,
  projectInputValues,
  toProjectPropertiesPatch,
  type ComponentInputControl,
  type SliderInputControl,
} from '../../lib/component-inputs'

export interface SensorControlPanelProps {
  part: HardwareComponent
  interactiveParts: HardwareComponent[]
  running: boolean
  runtime: HardwareRuntime | null
  sessionKeyBindings: Record<string, string>
  onChangeSessionKeyBinding: (partId: string, key: string | null) => void
  onSelectPart: (partId: string) => void
  onSaveProperties?: (partId: string, nextProperties: Record<string, unknown>) => void
  onClose: () => void
}

export function SensorControlPanel({
  part,
  interactiveParts,
  running,
  runtime,
  sessionKeyBindings,
  onChangeSessionKeyBinding,
  onSelectPart,
  onSaveProperties,
  onClose,
}: SensorControlPanelProps) {
  const def = getComponentInputDef(part.type)
  const initialValues = useMemo(
    () => ({
      ...projectInputValues(part.type, part.properties),
      ...(runtime?.getLiveComponentValues(part.id) ?? {}),
    }),
    [part.id, part.type, part.properties, runtime],
  )

  const [values, setValues] = useState<Record<string, unknown>>(() => initialValues)
  const [latchedKeys, setLatchedKeys] = useState<Record<string, boolean>>({})
  const [capturingKey, setCapturingKey] = useState(false)
  const activeHoldRef = useRef<{ eventRelease: string } | null>(null)
  const activeKeypadKeyRef = useRef<string | null>(null)

  // Release any momentary hold on unmount or part switch
  useEffect(() => {
    const partId = part.id
    return () => {
      if (activeHoldRef.current) {
        runtime?.dispatchElementEvent(partId, activeHoldRef.current.eventRelease)
        activeHoldRef.current = null
      }
      if (activeKeypadKeyRef.current) {
        runtime?.releaseKeypadKey(partId, activeKeypadKeyRef.current)
        activeKeypadKeyRef.current = null
      }
    }
  }, [part.id, runtime])

  // Escape closes popup (or cancels key capture)
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (capturingKey) {
        event.preventDefault()
        event.stopPropagation()
        if (event.key === 'Escape') {
          setCapturingKey(false)
          return
        }
        if (isModifierKey(event.key)) return
        onChangeSessionKeyBinding(part.id, event.key)
        if (!running && onSaveProperties) {
          onSaveProperties(part.id, { ...part.properties, key: event.key })
        }
        setCapturingKey(false)
        return
      }
      if (event.key === 'Escape') {
        onClose()
      }
    }
    window.addEventListener('keydown', onKeyDown, true)
    return () => window.removeEventListener('keydown', onKeyDown, true)
  }, [capturingKey, onChangeSessionKeyBinding, onClose, onSaveProperties, part.id, part.properties, running])

  const applyPatch = useCallback(
    (patch: Record<string, unknown>) => {
      setValues(prev => {
        const persistent = Object.fromEntries(
          Object.entries(patch).filter(([key]) => key !== 'trigger' && key !== 'toggle' && key !== 'send'),
        )
        return Object.keys(persistent).length > 0 ? { ...prev, ...persistent } : prev
      })
      runtime?.applyLiveValues(part.id, patch)
    },
    [part.id, runtime],
  )

  const handleReset = useCallback(() => {
    const defaults = projectInputValues(part.type, part.properties)
    setValues(defaults)
    runtime?.resetLiveComponentValues(part.id, defaults)
  }, [part.id, part.properties, part.type, runtime])

  const handleSaveInitial = useCallback(() => {
    if (!onSaveProperties) return
    const patch = toProjectPropertiesPatch(part.type, values)
    onSaveProperties(part.id, { ...part.properties, ...patch })
  }, [onSaveProperties, part.id, part.properties, part.type, values])

  if (!def) return null

  const boundKey =
    sessionKeyBindings[part.id] ??
    (typeof part.properties?.key === 'string' && part.properties.key ? part.properties.key : '')

  const hasPersistableControls = def.controls.some(
    ctrl => ctrl.type === 'slider' || ctrl.type === 'toggle' || ctrl.type === 'dip8',
  )

  const renderSlider = (ctrl: SliderInputControl) => {
    const rawVal = typeof values[ctrl.key] === 'number' ? (values[ctrl.key] as number) : ctrl.defaultValue
    const isLog = ctrl.scale === 'log'
    const sliderMin = isLog ? 0 : ctrl.min
    const sliderMax = isLog ? LOG_SLIDER_STEPS : ctrl.max
    const sliderStep = isLog ? 1 : ctrl.step
    const sliderPos = isLog ? logValueToSlider(rawVal, ctrl.min, ctrl.max) : rawVal
    const formatted = formatControlNumber(rawVal, ctrl.format)

    return (
      <div key={ctrl.key} className="hw-sensor-row">
        <div className="hw-sensor-row-top">
          <span className="hw-sensor-label">{ctrl.label}</span>
          <div className="hw-sensor-readout-wrap">
            {ctrl.format !== 'hex8' ? (
              <input
                type="number"
                className="hw-sensor-num-input"
                aria-label={`${ctrl.label} numeric value`}
                min={ctrl.min}
                max={ctrl.max}
                step={ctrl.step}
                value={Number.isFinite(rawVal) ? rawVal : ctrl.defaultValue}
                onChange={event => {
                  const parsed = Number(event.target.value)
                  if (!Number.isFinite(parsed)) return
                  const clamped = Math.min(ctrl.max, Math.max(ctrl.min, parsed))
                  applyPatch({ [ctrl.key]: clamped })
                }}
              />
            ) : (
              <span className="hw-sensor-hex-badge">{formatted}</span>
            )}
            {ctrl.unit && <span className="hw-sensor-unit">{ctrl.unit}</span>}
          </div>
        </div>
        <input
          type="range"
          className="hw-sensor-slider"
          aria-label={ctrl.label}
          min={sliderMin}
          max={sliderMax}
          step={sliderStep}
          value={sliderPos}
          onChange={event => {
            const raw = Number(event.target.value)
            const next = isLog ? logSliderToValue(raw, ctrl.min, ctrl.max) : raw
            applyPatch({ [ctrl.key]: next })
          }}
        />
        <div className="hw-sensor-ScaleEnds">
          <span>
            {formatControlNumber(ctrl.min, ctrl.format)}
            {ctrl.unit ? ` ${ctrl.unit}` : ''}
          </span>
          <span>
            {formatControlNumber(ctrl.max, ctrl.format)}
            {ctrl.unit ? ` ${ctrl.unit}` : ''}
          </span>
        </div>
      </div>
    )
  }

  const renderControl = (ctrl: ComponentInputControl) => {
    if (ctrl.type === 'slider') return renderSlider(ctrl)

    if (ctrl.type === 'toggle') {
      const active = Number(values[ctrl.key] ?? ctrl.defaultValue) >= 0.5
      return (
        <div key={ctrl.key} className="hw-sensor-row">
          <span className="hw-sensor-label">{ctrl.label}</span>
          <div className="hw-sensor-segmented" role="group" aria-label={ctrl.label}>
            <button
              type="button"
              className={!active ? 'is-active' : ''}
              onClick={() => applyPatch({ [ctrl.key]: 0 })}
            >
              {ctrl.offLabel ?? 'OFF'}
            </button>
            <button
              type="button"
              className={active ? 'is-active' : ''}
              onClick={() => applyPatch({ [ctrl.key]: 1 })}
            >
              {ctrl.onLabel ?? 'ON'}
            </button>
          </div>
        </div>
      )
    }

    if (ctrl.type === 'button') {
      return (
        <button
          key={ctrl.key}
          type="button"
          className="hw-sensor-action-btn"
          onClick={() => {
            if (ctrl.values) applyPatch(ctrl.values)
            if (ctrl.domEvent) {
              runtime?.dispatchElementEvent(
                part.id,
                ctrl.domEvent.name,
                ctrl.domEvent.detail,
                ctrl.domEvent.count ?? 1,
              )
            }
          }}
        >
          {ctrl.label}
        </button>
      )
    }

    if (ctrl.type === 'hold-button') {
      const latched = Boolean(latchedKeys[ctrl.key])
      const startHold = () => {
        if (latched) return
        activeHoldRef.current = { eventRelease: ctrl.releaseEvent }
        runtime?.dispatchElementEvent(part.id, ctrl.pressEvent, { pressed: true })
      }
      const endHold = () => {
        if (latched || !activeHoldRef.current) return
        runtime?.dispatchElementEvent(part.id, ctrl.releaseEvent, { pressed: false })
        activeHoldRef.current = null
      }
      const toggleLatch = () => {
        const next = !latched
        setLatchedKeys(prev => ({ ...prev, [ctrl.key]: next }))
        runtime?.dispatchElementEvent(part.id, next ? ctrl.pressEvent : ctrl.releaseEvent, {
          pressed: next,
        })
      }

      return (
        <div key={ctrl.key} className="hw-sensor-hold-group">
          <span className="hw-sensor-label">{ctrl.label}</span>
          <div className="hw-sensor-hold-buttons">
            <button
              type="button"
              className={`hw-sensor-action-btn ${latched ? 'is-latched' : ''}`}
              onPointerDown={startHold}
              onPointerUp={endHold}
              onPointerLeave={endHold}
              onPointerCancel={endHold}
            >
              {latched ? 'Held Down' : 'Press & Hold'}
            </button>
            <button
              type="button"
              className={`hw-sensor-latch-btn ${latched ? 'is-active' : ''}`}
              onClick={toggleLatch}
              title="Keep switch pressed hands-free"
            >
              {latched ? 'Unlatch' : 'Latch'}
            </button>
          </div>
          {ctrl.supportsKeyBinding && (
            <div className="hw-sensor-keybind-row">
              <span className="hw-sensor-sublabel">Keyboard shortcut</span>
              <div className="hw-sensor-keybind-actions">
                <button
                  type="button"
                  className={`hw-sensor-keybind-btn ${capturingKey ? 'is-capturing' : ''}`}
                  onClick={() => setCapturingKey(v => !v)}
                >
                  {capturingKey
                    ? 'Press any key…'
                    : boundKey
                      ? `Key: ${formatBoundKeyLabel(boundKey)}`
                      : 'Bind key…'}
                </button>
                {boundKey && !capturingKey && (
                  <button
                    type="button"
                    className="hw-sensor-keybind-clear"
                    aria-label="Clear keyboard shortcut"
                    onClick={() => {
                      onChangeSessionKeyBinding(part.id, null)
                      if (!running && onSaveProperties) {
                        const rest = { ...part.properties }
                        delete rest.key
                        onSaveProperties(part.id, rest)
                      }
                    }}
                  >
                    ×
                  </button>
                )}
              </div>
            </div>
          )}
        </div>
      )
    }

    if (ctrl.type === 'dip8') {
      const current = Array.isArray(values.values) && values.values.length === 8
        ? (values.values as number[])
        : ctrl.defaultValues
      return (
        <div key={ctrl.key} className="hw-sensor-row">
          <span className="hw-sensor-label">{ctrl.label}</span>
          <div className="hw-sensor-dip-grid" role="group" aria-label={ctrl.label}>
            {current.map((bit, idx) => {
              const on = Number(bit) === 1
              return (
                <button
                  key={idx}
                  type="button"
                  className={`hw-sensor-dip-switch ${on ? 'is-on' : ''}`}
                  aria-pressed={on}
                  onClick={() => {
                    const next = current.map((v, i) => (i === idx ? (on ? 0 : 1) : Number(v) ? 1 : 0))
                    applyPatch({ values: next })
                  }}
                >
                  <span className="hw-sensor-dip-num">{idx + 1}</span>
                  <span className="hw-sensor-dip-state">{on ? 'ON' : 'OFF'}</span>
                </button>
              )
            })}
          </div>
        </div>
      )
    }

    if (ctrl.type === 'keypad') {
      return (
        <div key={ctrl.key} className="hw-sensor-row">
          <span className="hw-sensor-label">{ctrl.label}</span>
          <div className="hw-sensor-keypad-grid">
            {ctrl.keys.map(key => {
              const release = () => {
                if (activeKeypadKeyRef.current === key) {
                  runtime?.releaseKeypadKey(part.id, key)
                  activeKeypadKeyRef.current = null
                }
              }
              return (
                <button
                  key={key}
                  type="button"
                  className="hw-sensor-keypad-btn"
                  onPointerDown={() => {
                    activeKeypadKeyRef.current = key
                    runtime?.pressKeypadKey(part.id, key)
                  }}
                  onPointerUp={release}
                  onPointerLeave={release}
                  onPointerCancel={release}
                >
                  {key}
                </button>
              )
            })}
          </div>
        </div>
      )
    }

    if (ctrl.type === 'preset-grid') {
      const cols = ctrl.columns ?? 3
      return (
        <div key={ctrl.key} className="hw-sensor-row">
          <span className="hw-sensor-label">{ctrl.label}</span>
          <div
            className="hw-sensor-preset-grid"
            style={{ gridTemplateColumns: `repeat(${cols}, minmax(0, 1fr))` }}
          >
            {ctrl.presets.map(preset => (
              <button
                key={preset.label}
                type="button"
                className="hw-sensor-preset-btn"
                onClick={() => {
                  if (preset.values) applyPatch(preset.values)
                  if (preset.domEvent) {
                    runtime?.dispatchElementEvent(part.id, preset.domEvent.name, preset.domEvent.detail)
                    if (preset.domEvent.releaseEvent) {
                      const rel = preset.domEvent.releaseEvent
                      window.setTimeout(() => runtime?.dispatchElementEvent(part.id, rel, preset.domEvent?.detail), 90)
                    }
                  }
                  if (typeof preset.dialDigit === 'number') {
                    runtime?.dialRotaryDigit(part.id, preset.dialDigit)
                  }
                }}
              >
                {preset.label}
              </button>
            ))}
          </div>
        </div>
      )
    }

    return null
  }

  return (
    <aside
      className="hw-sensor-popup"
      role="dialog"
      aria-label={`${def.title} controls`}
      onMouseDown={event => event.stopPropagation()}
      onPointerDown={event => event.stopPropagation()}
      onClick={event => event.stopPropagation()}
    >
      <div className="hw-sensor-popup-header">
        <div className="hw-sensor-popup-title-wrap">
          <div className="hw-sensor-popup-title-row">
            <Sliders size={13} className="hw-sensor-popup-icon" />
            <strong className="hw-sensor-popup-title">{def.title}</strong>
            <span className={`hw-sensor-live-pill ${running ? 'is-live' : ''}`}>
              {running ? 'LIVE' : 'PRESET'}
            </span>
          </div>
          <span className="hw-sensor-popup-sub">
            <code>{part.id}</code>
            {def.subtitle ? ` · ${def.subtitle}` : ''}
          </span>
        </div>
        <div className="hw-sensor-popup-actions">
          {hasPersistableControls && (
            <button
              type="button"
              className="hw-sensor-icon-btn"
              title="Reset to component defaults"
              aria-label="Reset controls"
              onClick={handleReset}
            >
              <RotateCcw size={13} />
            </button>
          )}
          <button
            type="button"
            className="hw-sensor-icon-btn"
            title="Close controls (Esc)"
            aria-label="Close live controls"
            onClick={onClose}
          >
            <X size={14} />
          </button>
        </div>
      </div>

      {interactiveParts.length > 1 && (
        <div className="hw-sensor-part-tabs" role="tablist" aria-label="Interactive components">
          {interactiveParts.map(item => (
            <button
              key={item.id}
              type="button"
              role="tab"
              aria-selected={item.id === part.id}
              className={`hw-sensor-part-tab ${item.id === part.id ? 'is-active' : ''}`}
              onClick={() => onSelectPart(item.id)}
            >
              {item.id}
            </button>
          ))}
        </div>
      )}

      <div className="hw-sensor-popup-body">
        {def.sections ? (
          <>
            {def.sections.map(section => {
              const sectionControls = def.controls.filter(
                ctrl => 'section' in ctrl && ctrl.section === section.id,
              )
              if (!sectionControls.length) return null
              return (
                <div key={section.id} className="hw-sensor-section">
                  <div className="hw-sensor-section-header">
                    <span>{section.icon}</span>
                    <span>{section.label}</span>
                  </div>
                  {sectionControls.map(renderControl)}
                </div>
              )
            })}
            {def.controls
              .filter(ctrl => !('section' in ctrl && ctrl.section))
              .map(renderControl)}
          </>
        ) : (
          def.controls.map(renderControl)
        )}
      </div>

      {!running && hasPersistableControls && onSaveProperties && (
        <div className="hw-sensor-popup-footer">
          <button
            type="button"
            className="hw-sensor-save-btn"
            onClick={handleSaveInitial}
          >
            Save as initial values
          </button>
        </div>
      )}
    </aside>
  )
}
