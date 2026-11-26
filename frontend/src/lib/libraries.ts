/**
 * Arduino Library Manager API client for WireUp.
 * Adapted from Velxio (`vendor/velxio/frontend/src/services/libraryService.ts`) under GNU AGPLv3.
 */

import { apiHeaders, apiUrl } from './api-base'

export {
  addLibraryToManifest,
  bareLibName,
  mergeSuggestedLibraries,
  normalizeLibName,
  removeLibraryFromManifest,
} from './library-manifest'

export interface ArduinoLibrary {
  name: string
  author?: string
  version?: string
  sentence?: string
  paragraph?: string
  website?: string
  category?: string
  provides_includes?: string[]
  releases?: Record<string, { version?: string; author?: string; sentence?: string }>
  latest?: {
    version: string
    sentence?: string
    paragraph?: string
    author?: string
    website?: string
    provides_includes?: string[]
  }
}

export interface InstalledLibrary {
  library?: {
    name: string
    version: string
    author?: string
    sentence?: string
    location?: string
  }
  name?: string
  version?: string
  author?: string
  sentence?: string
}

export interface LibraryActionResult {
  success: boolean
  library?: string
  installed_libraries?: string[]
  project_libraries?: string[]
  project_revision?: number
  resolved_from_header?: string
  deferred_to_compile?: boolean
  fallback?: boolean
  requested_version?: string
  stdout?: string
  error?: string
}

export const librariesApi = {
  async search(query: string): Promise<ArduinoLibrary[]> {
    const res = await fetch(apiUrl(`/api/libraries/search?q=${encodeURIComponent(query)}`), {
      headers: apiHeaders(),
    })
    const data = await res.json().catch(() => ({ detail: 'Failed to search libraries' }))
    if (!res.ok) {
      throw new Error(data.detail || data.error || 'Failed to search Arduino libraries')
    }
    return data.libraries || []
  },

  async list(): Promise<InstalledLibrary[]> {
    const res = await fetch(apiUrl('/api/libraries/list'), {
      headers: apiHeaders(),
    })
    const data = await res.json().catch(() => ({ detail: 'Failed to list libraries' }))
    if (!res.ok) {
      throw new Error(data.detail || data.error || 'Failed to list installed libraries')
    }
    return data.libraries || []
  },

  async install(name: string, version?: string, projectId?: string): Promise<LibraryActionResult> {
    const res = await fetch(apiUrl('/api/libraries/install'), {
      method: 'POST',
      headers: apiHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        name,
        version: version || null,
        project_id: projectId || null,
      }),
    })
    const data = await res.json().catch(() => ({ success: false, error: 'Failed to install library' }))
    if (!res.ok) {
      return { success: false, error: data.detail || data.error || `HTTP ${res.status}` }
    }
    return data as LibraryActionResult
  },

  async uninstall(name: string, projectId?: string): Promise<LibraryActionResult> {
    const res = await fetch(apiUrl('/api/libraries/uninstall'), {
      method: 'DELETE',
      headers: apiHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        name,
        project_id: projectId || null,
      }),
    })
    const data = await res.json().catch(() => ({ success: false, error: 'Failed to remove library' }))
    if (!res.ok) {
      return { success: false, error: data.detail || data.error || `HTTP ${res.status}` }
    }
    return data as LibraryActionResult
  },
}
