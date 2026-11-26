// Turning a failed request into something a user can act on.
//
// "Failed to load admin data" was the whole story the dashboard told for a
// 401 the API had already explained in `detail`, and a bare "Failed to fetch"
// for a network error — the browser's own wording, which says nothing about
// the API host. Both are reported below as the status plus the server's reason.

export interface ApiFailure {
  status: number
  detail: string
}

/** Read the API's `detail` (FastAPI's error shape) without throwing. */
export async function readApiFailure(response: Response): Promise<ApiFailure> {
  let detail = ''
  try {
    const body = (await response.clone().json()) as { detail?: unknown; message?: unknown } | null
    const candidate = body?.detail ?? body?.message
    detail = typeof candidate === 'string' ? candidate : ''
  } catch {
    // Not JSON (a proxy error page, an empty body): the status is all we have.
  }
  return { status: response.status, detail }
}

export function describeStatus(status: number, detail = ''): string {
  if (status === 401) {
    return 'Your session expired or the API rejected it (HTTP 401). Sign in again to continue.'
  }
  if (status === 403) {
    return detail ? `Not allowed (HTTP 403): ${detail}` : 'Your account is not allowed to do that (HTTP 403).'
  }
  if (status === 404) return detail ? `Not found (HTTP 404): ${detail}` : 'Not found (HTTP 404).'
  if (status === 402) {
    // The per-account usage allowance is spent. The backend's detail names the
    // numbers and says to switch to the free provider, so lead with it.
    return detail || 'This account has used up its usage allowance (HTTP 402). Ask the administrator to raise it.'
  }
  if (status === 429) return 'Too many requests right now (HTTP 429). Try again in a moment.'
  if (status >= 500) {
    return detail
      ? `The server failed (HTTP ${status}): ${detail}`
      : `The server failed (HTTP ${status}). Check the backend logs, then retry.`
  }
  return detail ? `${detail} (HTTP ${status})` : `The request failed (HTTP ${status}).`
}

/** One line for a failed fetch: HTTP status + reason, or a network explanation. */
export async function describeFailedResponse(response: Response, what: string): Promise<string> {
  const failure = await readApiFailure(response)
  return `${what}: ${describeStatus(failure.status, failure.detail)}`
}

/**
 * A thrown fetch (`TypeError: Failed to fetch`) means the request never left
 * the browser — wrong API origin, DNS, TLS, or the service is down — so name
 * the origin instead of repeating the browser's phrase.
 */
export function describeThrownError(error: unknown, apiOrigin: string): string {
  if (error instanceof TypeError) {
    return `Could not reach the WireUp API${apiOrigin ? ` at ${apiOrigin}` : ''}. ` +
      'It may be waking up or VITE_API_BASE_URL may point at the wrong host.'
  }
  return error instanceof Error && error.message ? error.message : 'The request failed.'
}
