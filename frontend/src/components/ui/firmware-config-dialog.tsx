import { useEffect, useRef, useState } from 'react'
import { Info, LoaderCircle, RotateCcw, ShieldCheck, Wrench, X } from 'lucide-react'
import { hardwareApi } from '../../lib/hardware'
import type { FirmwareConfigField, FirmwareConfigInstructions } from '../../lib/hardware'

/** Sensitive values are never returned by the server; blank means keep the sketch literal. */
function initialValue(field: FirmwareConfigField): string {
  return field.sensitive ? '' : field.current_value
}

export function FirmwareConfigDialog({
  projectId,
  fields,
  onClose,
  onSubmit,
}: {
  projectId: string
  fields: FirmwareConfigField[]
  onClose: () => void
  onSubmit: (values: Record<string, string>) => Promise<void> | void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [values, setValues] = useState<Record<string, string>>(() =>
    Object.fromEntries(fields.map(field => [field.id, initialValue(field)])),
  )
  const [revealed, setRevealed] = useState<Record<string, boolean>>({})
  const [instructions, setInstructions] = useState<Record<string, FirmwareConfigInstructions>>({})
  const [loadingField, setLoadingField] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    dialog.current?.showModal()
    return () => dialog.current?.close()
  }, [])

  const update = (id: string, value: string) => {
    setValues(current => ({ ...current, [id]: value }))
    setError('')
  }

  const loadInstructions = async (field: FirmwareConfigField) => {
    setLoadingField(field.id)
    setError('')
    try {
      const result = await hardwareApi.firmwareConfigInstructions(projectId, field.id)
      setInstructions(current => ({ ...current, [field.id]: result }))
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Could not load instructions.')
    } finally {
      setLoadingField('')
    }
  }

  const submit = async () => {
    if (submitting) return
    setSubmitting(true)
    setError('')
    try {
      // An empty input means "leave the literal already in the sketch alone".
      // Sensitive fields arrive blank by design, so never submit those blanks.
      await onSubmit(Object.fromEntries(
        fields.map(field => [field.id, values[field.id] ?? '']).filter(([, value]) => value !== ''),
      ))
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Could not compile with these values.')
      setSubmitting(false)
    }
  }

  return <dialog ref={dialog} className="hw-board-flash hw-firmware-config" aria-label="Firmware configuration" onCancel={event => { event.preventDefault(); onClose() }}>
    <header><strong><Wrench size={16} /> Firmware configuration</strong><button aria-label="Close firmware configuration" onClick={onClose}><X size={15} /></button></header>
    <p>WireUp found values in this sketch that belong to your network or account. Fill them before compiling. They are applied only to the temporary build and are never saved into the project.</p>
    {fields.map(field => {
      const help = instructions[field.id]
      const visible = !field.sensitive || revealed[field.id] === true
      return <section className="hw-config-field" key={field.id} aria-label={field.label}>
        <div className="hw-config-field-head">
          <label htmlFor={`config-${field.id}`}><strong>{field.label}</strong><small>{field.name} · line {field.line} · {field.kind.replaceAll('-', ' ')}{field.sensitive && field.configured ? ' · saved in sketch' : ''}</small></label>
          <button
            type="button"
            className="hw-config-info"
            aria-label={`Instructions for ${field.label}`}
            title="How do I get this value?"
            disabled={loadingField === field.id}
            onClick={() => void loadInstructions(field)}
          >
            {loadingField === field.id ? <LoaderCircle size={13} className="hw-spin" /> : <Info size={13} />} i
          </button>
        </div>
        <div className="hw-config-input">
          <input
            id={`config-${field.id}`}
            type={visible ? 'text' : 'password'}
            autoComplete={field.sensitive ? 'new-password' : 'off'}
            spellCheck={false}
            value={values[field.id] ?? ''}
            placeholder={field.sensitive
              ? (field.configured ? 'Saved in sketch — leave blank to keep' : `Enter ${field.label}`)
              : (field.current_value || `Enter ${field.label}`)}
            onChange={event => update(field.id, event.target.value)}
          />
          {field.sensitive && <button type="button" onClick={() => setRevealed(current => ({ ...current, [field.id]: !current[field.id] }))}>{visible ? 'Hide' : 'Show'}</button>}
          <button type="button" title={field.sensitive ? 'Clear the override and keep the sketch value' : 'Restore the value in the sketch'} onClick={() => update(field.id, initialValue(field))}>{field.sensitive ? 'Clear' : 'Reset'}</button>
        </div>
        {help && <div className="hw-config-help" role="status">
          <span>{help.source === 'opencode' ? 'AI instructions from local OpenCode' : 'Offline instructions (OpenCode unavailable)'}</span>
          <pre>{help.instructions}</pre>
        </div>}
      </section>
    })}
    {error && <p role="alert">{error}</p>}
    <p className="hw-config-privacy"><ShieldCheck size={14} /> Only field names and kinds are sent to the AI helper. Your submitted values go straight to the compiler process for this build.</p>
    <footer>
      <button type="button" onClick={() => {
        setValues(Object.fromEntries(fields.map(field => [field.id, initialValue(field)])))
        setInstructions({})
        setError('')
      }}><RotateCcw size={13} /> Use sketch values</button>
      <button type="button" onClick={onClose} disabled={submitting}>Cancel</button>
      <button type="button" className="hw-config-compile" disabled={submitting} onClick={() => void submit()}>
        {submitting ? <LoaderCircle size={13} className="hw-spin" /> : <Wrench size={13} />}
        {submitting ? 'Compiling…' : 'Compile with these values'}
      </button>
    </footer>
  </dialog>
}
