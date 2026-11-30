// Deployment configuration for a separately hosted backend (e.g. Render).
// VITE_API_BASE_URL must be an origin like https://wireup-api.onrender.com with no
// trailing path; an empty value keeps same-origin requests (Vite dev proxy).
export const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL ?? '').trim().replace(/\/+$/, '')
export const DESKTOP_CLOUD_API_BASE_URL = import.meta.env.VITE_DESKTOP_BUILD === '1'
  ? (import.meta.env.VITE_DESKTOP_API_BASE_URL ?? '').trim().replace(/\/+$/, '')
  : ''
// Agent endpoint. An explicit VITE_AGENT_BASE_URL always wins (useful for a
// hosted agent or a non-default local port). Otherwise:
//   - the packaged desktop app (loopback origin) talks to the local agent on
//     port 4097, which Electron starts beside the local backend;
//   - a hosted build talks to the agent on its own origin;
//   - browser dev keeps the hosted default unless configured.
function resolveAgentBase(): string {
  const configured = (import.meta.env.VITE_AGENT_BASE_URL ?? '').trim().replace(/\/+$/, '')
  if (configured) return configured
  if (typeof window !== 'undefined') {
    const { hostname, origin } = window.location
    // Desktop (and browser dev) runs the local agent beside the local backend.
    if (hostname === '127.0.0.1' || hostname === 'localhost') {
      return 'http://127.0.0.1:4097'
    }
    if (import.meta.env.PROD) return origin
  }
  return 'https://wireup-agent.onrender.com'
}

export const AGENT_BASE_URL = resolveAgentBase()

export const isDesktopCloudEnabled = Boolean(DESKTOP_CLOUD_API_BASE_URL)

/** True when the hosted backend/agent requires an email/password session. */
export function isLoginRequired(): boolean {
  return Boolean(API_BASE_URL || DESKTOP_CLOUD_API_BASE_URL || import.meta.env.VITE_REQUIRE_LOGIN === '1')
}

/**
 * Desktop builds sign in through the local agent, which checks the account with
 * the hosted service. The installer launches the SPA from a random loopback
 * port; a loopback origin is that installed app. Hosted frontend builds use
 * `isLoginRequired()` and the backend session instead.
 */
export function isAgentAuthRequired(): boolean {
  if (import.meta.env.VITE_REQUIRE_AGENT_LOGIN === '1') return true
  if (API_BASE_URL || DESKTOP_CLOUD_API_BASE_URL || import.meta.env.VITE_REQUIRE_LOGIN === '1' || !import.meta.env.PROD || typeof window === 'undefined') {
    return false
  }
  return /^https?:\/\/(?:127\.0\.0\.1|localhost)(?::\d+)?$/.test(window.location.origin)
}

/** Absolute URL for an endpoint on the hosted agent. */
export function agentUrl(path: string): string {
  return AGENT_BASE_URL + path
}

/** Account and admin APIs use the hosted service in desktop builds. */
export function cloudApiUrl(path: string): string {
  return (DESKTOP_CLOUD_API_BASE_URL || API_BASE_URL) + path
}

export function apiUrl(path: string): string {
  if (DESKTOP_CLOUD_API_BASE_URL && /^\/api\/(?:auth|admin)(?:\/|$)/.test(path)) {
    return DESKTOP_CLOUD_API_BASE_URL + path
  }
  return API_BASE_URL + path
}

/**
 * The signed-in identity lives in an HttpOnly cookie. Never put a user token in
 * localStorage or an Authorization header from the browser.
 */
export function apiHeaders(extra: Record<string, string> = {}): Record<string, string> {
  return { ...extra }
}

function isCredentialedUrl(url: string): boolean {
  if (url.startsWith('/api/') || url.startsWith('/login')) return true
  const bases = [API_BASE_URL, DESKTOP_CLOUD_API_BASE_URL, AGENT_BASE_URL].filter(Boolean) as string[]
  return bases.some(base => url === base || url.startsWith(`${base}/`))
}

/**
 * Patch fetch once at startup so every API/agent call carries the session
 * cookie, including older call sites that only pass headers.
 */
export function installCookieFetch(): void {
  if (typeof window === 'undefined') return
  const original = window.fetch.bind(window)
  window.fetch = (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    let url = ''
    if (typeof input === 'string') url = input
    else if (input instanceof URL) url = input.href
    else url = input.url
    if (!isCredentialedUrl(url) || init?.credentials) return original(input, init)
    return original(input, { ...init, credentials: 'include' })
  }
}
