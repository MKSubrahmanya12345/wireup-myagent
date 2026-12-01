import { useCallback, useEffect, useState } from 'react'
import { AlertTriangle, Check, Download, LoaderCircle, RefreshCw, X } from 'lucide-react'
import './update-button.css'

type CheckResult = WireUpUpdateCheck
type ApplyResult = WireUpUpdateApply

/** Global update control for the installed desktop app. */
export function UpdateButton() {
  const desktop = typeof window === 'undefined' ? undefined : window.wireupDesktop
  const [open, setOpen] = useState(false)
  const [checking, setChecking] = useState(false)
  const [applying, setApplying] = useState(false)
  const [check, setCheck] = useState<CheckResult | null>(null)
  const [message, setMessage] = useState('')

  const runCheck = useCallback(async () => {
    if (!desktop?.updateCheck) return
    setChecking(true)
    setMessage('')
    try {
      const result = await desktop.updateCheck()
      setCheck(result)
      if (!result.ok) setMessage(result.error || 'Could not check for updates.')
    } catch (error) {
      setMessage(error instanceof Error ? error.message : 'Could not check for updates.')
    } finally {
      setChecking(false)
    }
  }, [desktop])

  useEffect(() => {
    if (desktop?.updateCheck) void runCheck()
  }, [desktop, runCheck])

  const apply = async () => {
    if (!desktop?.updateApply || applying) return
    setApplying(true)
    setMessage('Downloading the update. WireUp will restart when it is ready…')
    try {
      const result: ApplyResult = await desktop.updateApply()
      if (!result.ok) {
        setMessage(result.error || 'Update failed. Nothing was changed.')
        setApplying(false)
      } else {
        setMessage(result.upToDate ? 'You are already on the latest version.' : 'Update installed. Restarting…')
      }
    } catch (error) {
      setMessage(error instanceof Error ? error.message : 'Update failed.')
      setApplying(false)
    }
  }

  if (!desktop?.updateCheck) return null

  const available = Boolean(check?.updateAvailable)
  const busy = checking || applying

  return (
    <div className="wu-update-root">
      {open && (
        <section className="wu-update-panel" role="dialog" aria-label="Software update">
          <div className="wu-update-head">
            <span>Software update</span>
            <button type="button" aria-label="Close update panel" onClick={() => setOpen(false)} disabled={applying}>
              <X size={15} />
            </button>
          </div>

          <div className="wu-update-versions">
            <span>Installed <strong>{check?.currentVersion || '—'}</strong></span>
            <span>Latest <strong>{check?.latestVersion || '—'}</strong></span>
          </div>

          {available && !applying && (
            <p className="wu-update-available">
              <Download size={14} aria-hidden /> Version {check?.latestVersion} is ready to install.
            </p>
          )}

          {message && (
            <p className={`wu-update-message${/fail|error|could not/i.test(message) ? ' is-error' : ''}`} role="status">
              {/fail|error|could not/i.test(message) ? <AlertTriangle size={14} aria-hidden /> : <Check size={14} aria-hidden />}
              <span>{message}</span>
            </p>
          )}

          <div className="wu-update-actions">
            {available && !applying ? (
              <button type="button" className="wu-update-primary" onClick={() => void apply()}>
                <Download size={14} aria-hidden /> Update &amp; restart
              </button>
            ) : (
              <button type="button" className="wu-update-secondary" onClick={() => void runCheck()} disabled={busy}>
                {checking ? <LoaderCircle size={14} className="wu-update-spin" aria-hidden /> : <RefreshCw size={14} aria-hidden />}
                Check again
              </button>
            )}
          </div>
        </section>
      )}

      <button
        type="button"
        className={`wu-update-fab${available ? ' has-update' : ''}`}
        onClick={() => setOpen(value => !value)}
        aria-label={available ? `Update available: ${check?.latestVersion}` : 'Check for updates'}
      >
        {applying ? <LoaderCircle size={16} className="wu-update-spin" aria-hidden /> : <RefreshCw size={15} aria-hidden />}
        <span>{available ? 'Update available' : 'Update'}</span>
        {available && <i className="wu-update-dot" aria-hidden />}
      </button>
    </div>
  )
}
