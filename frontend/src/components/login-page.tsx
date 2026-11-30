import { useState, type CSSProperties, type FormEvent } from 'react'
import { agentUrl, apiUrl, isAgentAuthRequired } from '@/lib/api-base'

/** Email/password sign-in for the hosted agent (desktop) or backend (hosted UI). */
export function LoginPage() {
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const useAgent = isAgentAuthRequired()

  function safeNext(): string {
    const value = new URLSearchParams(window.location.search).get('next') || '/'
    return value.startsWith('/') && !value.startsWith('//') ? value : '/'
  }

  async function onSubmit(event: FormEvent) {
    event.preventDefault()
    setError('')
    setBusy(true)
    try {
      const loginUrl = useAgent ? agentUrl('/api/login') : apiUrl('/api/auth/login')
      const payload = useAgent
        ? { email: email.trim(), password, next: safeNext() }
        : { email: email.trim(), password }
      const response = await fetch(loginUrl, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })
      const data = await response.json().catch(() => ({}))
      if (!response.ok) throw new Error(data.detail || `HTTP ${response.status}`)
      if (useAgent) {
        const session = await fetch(agentUrl('/api/me'), { credentials: 'include' })
        if (!session.ok) throw new Error('Sign-in was not accepted. Try again.')
      }
      window.location.assign(safeNext())
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Sign in failed')
      setBusy(false)
    }
  }

  return (
    <main style={styles.page}>
      <form onSubmit={onSubmit} style={styles.card}>
        <h1 style={styles.title}>WireUp</h1>
        <p style={styles.subtitle}>Sign in with the email and password your administrator gave you.</p>
        <label style={styles.label} htmlFor="login-email">Email</label>
        <input
          id="login-email"
          style={styles.input}
          type="email"
          autoComplete="username"
          required
          autoFocus
          value={email}
          onChange={event => setEmail(event.target.value)}
        />
        <label style={styles.label} htmlFor="login-password">Password</label>
        <input
          id="login-password"
          style={styles.input}
          type="password"
          autoComplete="current-password"
          required
          value={password}
          onChange={event => setPassword(event.target.value)}
        />
        <button style={styles.button} type="submit" disabled={busy}>
          {busy ? 'Signing in…' : 'Sign in'}
        </button>
        {error && <p style={styles.error} role="alert">{error}</p>}
        {!useAgent && (
          <button
            style={styles.linkButton}
            type="button"
            onClick={async () => {
              setError('')
              try {
                const response = await fetch(apiUrl('/api/auth/request-access'), {
                  method: 'POST',
                  credentials: 'include',
                  headers: { 'Content-Type': 'application/json' },
                  body: JSON.stringify({ email: email.trim() }),
                })
                const data = await response.json().catch(() => ({}))
                if (!response.ok) throw new Error(data.detail || `HTTP ${response.status}`)
                setError(data.message || 'Your request is with the administrator.')
              } catch (reason) {
                setError(reason instanceof Error ? reason.message : 'Request failed')
              }
            }}
          >
            Request access
          </button>
        )}
      </form>
    </main>
  )
}

const styles: Record<string, CSSProperties> = {
  page: {
    minHeight: '100vh',
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'center',
    padding: 24,
    background: '#0e0e10',
    color: '#ededed',
    font: '15px/1.55 ui-sans-serif, system-ui, -apple-system, sans-serif',
  },
  card: {
    width: '100%',
    maxWidth: 380,
    padding: 24,
    borderRadius: 12,
    border: '1px solid #2a2a2e',
    background: '#17171a',
  },
  title: { margin: 0, fontSize: 20 },
  subtitle: { margin: '4px 0 18px', color: '#9a9aa0', fontSize: 13 },
  label: { display: 'block', margin: '12px 0 6px', color: '#a8a8ae', fontSize: 13 },
  input: {
    width: '100%', boxSizing: 'border-box', padding: '10px 12px', borderRadius: 8,
    border: '1px solid #333', background: '#101012', color: '#fff', font: 'inherit',
  },
  button: {
    width: '100%', marginTop: 20, padding: '10px 12px', borderRadius: 8,
    border: '1px solid #4378c7', background: '#2d5fa8', color: '#fff', font: 'inherit', cursor: 'pointer',
  },
  linkButton: {
    marginTop: 14, padding: 0, border: 0, background: 'none', color: '#8fa8c7',
    font: 'inherit', cursor: 'pointer',
  },
  error: { marginTop: 14, color: '#ffb4bc', fontSize: 13 },
}
