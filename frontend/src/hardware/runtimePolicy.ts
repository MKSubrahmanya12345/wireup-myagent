// Pure recovery rules for the browser runtime. Kept free of vendor/emulator imports so
// they can be reasoned about and unit-tested without a browser.

export type CloseDecision = {
  /** Status shown in the workspace status bar and the run notice. */
  status: string
  /** Whether a dropped socket should be retried with backoff. */
  retry: boolean
  /**
   * Whether the local emulator must be stopped by this close. It must stay false for
   * every transport failure: the emulator runs in the page, so killing it turned a
   * reconnectable blip into a silently frozen circuit.
   */
  stopEmulator: boolean
}

/**
 * Close codes:
 * 4410 the backend replaced this socket with a newer connection (another tab took over)
 * 4409 another browser already owns the project runtime
 * 4403 the project runtime token was rejected
 * 4404 the backend has no such project (ephemeral storage was wiped)
 * anything else is a transport failure: deploy, spin-down, proxy, network
 */
export function connectionStatusForClose(code: number): CloseDecision {
  if (code === 4410) return { status: 'Replaced', retry: false, stopEmulator: true }
  if (code === 4409) return { status: 'Owned by another browser', retry: false, stopEmulator: true }
  if (code === 4403) return { status: 'Runtime authorization failed', retry: false, stopEmulator: false }
  if (code === 4404) return { status: 'Project missing on server', retry: false, stopEmulator: false }
  return { status: 'Disconnected', retry: true, stopEmulator: false }
}

export type HeartbeatInput = {
  hidden: boolean
  socketOpen: boolean
  now: number
  /** Timestamp of the last message received from the server. */
  lastActivity: number
}

/**
 * What the heartbeat should do on this tick.
 *
 * Liveness is measured from the last received message, never from "did my timer fire
 * and get an answer": browsers throttle background timers to about once a minute, so a
 * delayed tick says nothing about the socket. A hidden tab therefore does nothing.
 */
export function heartbeatAction(input: HeartbeatInput, timeoutMs: number): 'idle' | 'ping' | 'drop' {
  if (!input.socketOpen) return 'idle'
  if (input.hidden) return 'idle'
  if (input.now - input.lastActivity > timeoutMs) return 'drop'
  return 'ping'
}

export type ProgressVerdict = 'running' | 'paused-hidden' | 'stalled' | 'stopped'

export type ProgressInput = {
  /** A run is supposed to be executing (Run succeeded and no stop since). */
  expectedRunning: boolean
  /** The emulator's own loop flag. False means it was stopped or halted. */
  emulatorRunning: boolean
  hidden: boolean
  now: number
  /** When guest cycles last increased. */
  lastProgressAt: number
}

/**
 * Can the simulation honestly claim to be running *right now*?
 *
 * The AVR/Pico loops are driven by requestAnimationFrame, which browsers suspend for
 * hidden tabs, and the guest clock is clamped per frame, so a hidden tab freezes guest
 * time rather than catching up. Reporting `running: true` for that state is a lie the UI
 * and the agent/MCP observation path would both repeat, so it is reported as
 * `paused-hidden` instead. A freeze while visible is reported as `stalled`.
 */
export function progressVerdict(input: ProgressInput, graceMs: number): ProgressVerdict {
  if (!input.expectedRunning || !input.emulatorRunning) return 'stopped'
  // Guest cycles advanced inside the grace window: this also covers the first frames
  // after the tab becomes visible again, when the loop resumes where it left off.
  if (input.now - input.lastProgressAt <= graceMs) return 'running'
  return input.hidden ? 'paused-hidden' : 'stalled'
}
