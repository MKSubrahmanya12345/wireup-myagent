export {}

declare global {
  interface WireUpUpdateCheck {
    ok: boolean
    currentVersion?: string
    latestVersion?: string
    updateAvailable?: boolean
    notes?: string
    error?: string
  }

  interface WireUpUpdateApply {
    ok: boolean
    upToDate?: boolean
    version?: string
    previousVersion?: string
    requirementsUpdated?: boolean
    shellUpdatePending?: boolean
    logs?: string[]
    error?: string
  }

  interface Window {
    wireupDesktop?: {
      health: () => Promise<Record<string, unknown>>
      openExternal: (url: string) => Promise<{ ok: boolean; error?: string }>
      updateCheck: () => Promise<WireUpUpdateCheck>
      updateApply: () => Promise<WireUpUpdateApply>
    }
  }
}
