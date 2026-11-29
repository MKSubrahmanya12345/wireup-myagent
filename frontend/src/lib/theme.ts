import { useCallback, useEffect, useState } from 'react'

/**
 * Light / dark appearance for the project workspace.
 *
 * The choice lives on <html data-theme="light|dark"> (plus shadcn's `.dark`
 * class). Workspace CSS resolves every color with `light-dark()`, driven by
 * `color-scheme`, so flipping the attribute re-themes the whole page at once.
 * With no saved choice we follow the system appearance, like Apple apps do.
 */
export type Theme = 'light' | 'dark'

const STORAGE_KEY = 'wireup-theme'

function savedTheme(): Theme | null {
  try {
    const value = window.localStorage.getItem(STORAGE_KEY)
    return value === 'light' || value === 'dark' ? value : null
  } catch {
    return null
  }
}

function systemTheme(): Theme {
  return window.matchMedia?.('(prefers-color-scheme: light)').matches ? 'light' : 'dark'
}

export function readTheme(): Theme {
  return savedTheme() ?? systemTheme()
}

export function applyTheme(theme: Theme) {
  const root = document.documentElement
  root.dataset.theme = theme
  root.classList.toggle('dark', theme === 'dark')
}

export function currentTheme(): Theme {
  return document.documentElement.dataset.theme === 'light' ? 'light' : 'dark'
}

/**
 * `fallback` pins the appearance used when the user has never chosen one
 * (instead of following the system), e.g. the always-pearl-white landing page.
 */
export function useTheme(fallback?: Theme) {
  const [theme, setTheme] = useState<Theme>(() => savedTheme() ?? fallback ?? systemTheme())

  useEffect(() => { applyTheme(theme) }, [theme])

  // Track the system appearance until the user makes an explicit choice.
  useEffect(() => {
    const query = window.matchMedia?.('(prefers-color-scheme: light)')
    if (!query || fallback) return
    const update = () => { if (!savedTheme()) setTheme(query.matches ? 'light' : 'dark') }
    query.addEventListener('change', update)
    return () => query.removeEventListener('change', update)
  }, [fallback])

  const toggleTheme = useCallback(() => {
    setTheme(previous => {
      const next: Theme = previous === 'dark' ? 'light' : 'dark'
      try { window.localStorage.setItem(STORAGE_KEY, next) } catch { /* private mode */ }
      return next
    })
  }, [])

  return { theme, toggleTheme }
}
