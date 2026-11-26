/**
 * Pure Arduino library manifest helpers.
 * Adapted from Velxio (`vendor/velxio/frontend/src/utils/libraryManifest.ts`) under GNU AGPLv3.
 */

export function normalizeLibName(name: string): string {
  return (name || '').toLowerCase().replace(/[^a-z0-9]/g, '')
}

export function bareLibName(spec: string): string {
  const clean = (spec || '').trim()
  if (clean.includes('@wokwi:')) {
    return clean.split('@wokwi:')[0].trim()
  }
  const at = clean.lastIndexOf('@')
  return at > 0 ? clean.slice(0, at).trim() : clean
}

export function addLibraryToManifest(current: string[] | undefined, spec: string): string[] | null {
  const name = bareLibName(spec).trim()
  if (!name) return null
  const norm = normalizeLibName(name)
  const have = new Set((current ?? []).map((item) => normalizeLibName(bareLibName(item))))
  if (!norm || have.has(norm)) return null
  return [...(current ?? []), name]
}

export function removeLibraryFromManifest(current: string[] | undefined, spec: string): string[] | null {
  if (!current?.length) return null
  const norm = normalizeLibName(bareLibName(spec))
  const next = current.filter((item) => normalizeLibName(bareLibName(item)) !== norm)
  return next.length === current.length ? null : next
}

export function mergeSuggestedLibraries(
  current: string[] | undefined,
  suggested: Record<string, string[]> | null | undefined,
): string[] | null {
  if (!suggested) return null
  const have = new Set((current ?? []).map((item) => normalizeLibName(bareLibName(item))))
  const additions: string[] = []
  for (const candidates of Object.values(suggested)) {
    if (!Array.isArray(candidates) || candidates.length !== 1) continue
    const name = String(candidates[0] ?? '').trim()
    if (!name) continue
    const norm = normalizeLibName(bareLibName(name))
    if (!norm || have.has(norm)) continue
    have.add(norm)
    additions.push(name)
  }
  return additions.length ? [...(current ?? []), ...additions] : null
}
