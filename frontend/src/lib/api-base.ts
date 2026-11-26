// Deployment configuration for a separately hosted backend (e.g. Render).
// VITE_API_BASE_URL must be an origin like https://wireup-api.onrender.com with no
// trailing path; an empty value keeps same-origin requests (Vite dev proxy).
export const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL ?? '').trim().replace(/\/+$/, '')
export const DESKTOP_CLOUD_API_BASE_URL = import.meta.env.VITE_DESKTOP_BUILD === '1'
  ? (import.meta.env.VITE_DESKTOP_API_BASE_URL ?? '').trim().replace(/\/+$/, '')
  : ''

export const isDesktopCloudEnabled = Boolean(DESKTOP_CLOUD_API_BASE_URL)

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

let authTokenOverride: string | null | undefined

/** Keep requests authenticated in privacy modes where localStorage writes fail. */
export function setApiAuthToken(token: string | null): void {
  authTokenOverride = token
}

export function apiHeaders(extra: Record<string, string> = {}): Record<string, string> {
  // User identity is the authorization boundary. Never bundle the deployment-wide
  // ingress/service bearer into public JavaScript: every visitor can inspect it.
  let jwtToken: string | null = authTokenOverride ?? null
  if (authTokenOverride === undefined) {
    try { jwtToken = localStorage.getItem('wireup_auth_token') } catch { /* private-mode storage may be unavailable */ }
  }
  const headers: Record<string, string> = { ...extra }
  if (jwtToken) headers.Authorization = `Bearer ${jwtToken}`
  return headers
}
