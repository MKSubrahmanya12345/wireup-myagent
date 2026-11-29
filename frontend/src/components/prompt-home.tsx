import { useEffect, useRef, useState } from 'react'
import type { CSSProperties, PointerEvent as ReactPointerEvent } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { ArrowUp, Check, LoaderCircle, Moon, Sun } from 'lucide-react'
import { hardwareApi } from '@/lib/hardware'
import { projectTitle } from '@/lib/project-title'
import { useTheme } from '@/lib/theme'
import './prompt-home.css'

// Ported from wireup/frontend/src/components/projects/platform-home.tsx so the
// served frontend keeps the exact one-sentence composer and submit behavior.
const PROMPTS = [
  'Temperature display on an OLED',
  'Motion-activated night light',
  'Servo that tracks a potentiometer',
  'Traffic light with pedestrian button',
]

const RUN_LINES = [
  { label: 'Compile', text: 'placing Arduino Uno + LED' },
  { label: 'Wire', text: 'wiring D13 → 220R → LED' },
  { label: 'Build', text: 'compiling firmware... ok' },
  { label: 'Verify', text: "emulator: serial 'blink' x3 verified" },
]

const REPO_URL = 'https://github.com/MKSubrahmanya12345/wireup-myagent'

/** Stagger index for the page-load choreography. */
const rise = (index: number) => ({ '--i': index } as CSSProperties)

function usePrefersReducedMotion() {
  const [reduced, setReduced] = useState(false)
  useEffect(() => {
    const query = window.matchMedia('(prefers-reduced-motion: reduce)')
    const update = () => setReduced(query.matches)
    update()
    query.addEventListener('change', update)
    return () => query.removeEventListener('change', update)
  }, [])
  return reduced
}

/** The tilted Uno on a dark grid floor; the D13 LED blinks while "verify" runs. */
function BoardStage({ led }: { led: 'off' | 'blink' | 'on' }) {
  return (
    <div className="ph-stage" data-led={led} aria-hidden>
      <div className="ph-stage-floor" />
      <div className="ph-stage-glow" />
      <div className="ph-board">
        <img className="ph-board-edge" src="/boards/arduino-uno.svg" alt="" draggable={false} />
        <img className="ph-board-top" src="/boards/arduino-uno.svg" alt="" draggable={false} />
        <span className="ph-led-halo" />
        <span className="ph-led"><i /></span>
      </div>
    </div>
  )
}

/** A looping "agent run" transcript, typed out character by character. */
function RunCard() {
  const reduced = usePrefersReducedMotion()
  const [visible, setVisible] = useState(0)
  const [typed, setTyped] = useState('')

  useEffect(() => {
    if (reduced) return
    let timer: ReturnType<typeof setTimeout>
    const line = RUN_LINES[visible]
    if (!line) {
      timer = setTimeout(() => { setVisible(0); setTyped('') }, 3200)
      return () => clearTimeout(timer)
    }
    if (typed.length < line.text.length) {
      timer = setTimeout(() => setTyped(line.text.slice(0, typed.length + 1)), 24)
    } else {
      timer = setTimeout(() => { setVisible(value => value + 1); setTyped('') }, visible === RUN_LINES.length - 1 ? 1900 : 480)
    }
    return () => clearTimeout(timer)
  }, [typed, visible, reduced])

  const done = reduced || visible >= RUN_LINES.length
  const led = done ? 'on' : visible === RUN_LINES.length - 1 ? 'blink' : 'off'

  return (
    <div className="ph-glass ph-run">
      <div className="ph-run-head">
        <span className="ph-lights" aria-hidden><i /><i /><i /></span>
        <span className="ph-run-title">Agent Run</span>
        <span className="ph-inset ph-status" data-done={done || undefined}>
          {done ? <Check size={12} strokeWidth={2.6} /> : <i aria-hidden />}
          {done ? 'Verified' : 'Running…'}
        </span>
      </div>
      <ol className="ph-run-lines" aria-label="Example agent run">
        {RUN_LINES.map((line, index) => {
          const live = !reduced && index === visible
          const complete = reduced || index < visible
          return (
            <li key={line.label} data-state={complete ? 'done' : live ? 'live' : 'idle'}>
              <span className="ph-run-num">{String(index + 1).padStart(2, '0')}</span>
              <span className="ph-run-text">
                <b>{line.label}</b>{' '}
                {live ? typed : complete ? line.text : ''}
                {live && <span className="ph-caret" aria-hidden />}
              </span>
              <span className="ph-run-mark">
                {complete && <Check size={15} strokeWidth={2.4} aria-label="done" />}
                {live && <LoaderCircle size={15} strokeWidth={2.4} className="ph-spin" aria-label="running" />}
              </span>
            </li>
          )
        })}
      </ol>
      <BoardStage led={led} />
    </div>
  )
}

export function PromptHome() {
  const [prompt, setPrompt] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const textarea = useRef<HTMLTextAreaElement | null>(null)
  const root = useRef<HTMLDivElement | null>(null)
  const frame = useRef(0)
  const navigate = useNavigate()
  const { theme, toggleTheme } = useTheme('light')

  useEffect(() => () => cancelAnimationFrame(frame.current), [])

  const create = async (description = prompt.trim()) => {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      const project = await hardwareApi.createProject(projectTitle(description))
      navigate(`/project/${project.id}`, { state: { initialPrompt: description } })
    } catch (error) {
      setError(error instanceof Error ? error.message : 'Could not create your workspace.')
      setBusy(false)
    }
  }

  // The primary action is always live: an empty box points at the box instead of
  // doing nothing (a disabled button that looks disabled converts nobody).
  const build = () => {
    if (!prompt.trim()) { textarea.current?.focus(); return }
    void create()
  }

  // Cursor-reactive aura: a soft light that drifts after the pointer, so the
  // frosted panels visibly refract as you move.
  const trackPointer = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.pointerType !== 'mouse') return
    const { clientX, clientY } = event
    cancelAnimationFrame(frame.current)
    frame.current = requestAnimationFrame(() => {
      root.current?.style.setProperty('--ph-mx', `${clientX}px`)
      root.current?.style.setProperty('--ph-my', `${clientY}px`)
    })
  }

  return (
    <div className="ph" ref={root} onPointerMove={trackPointer}>
      <div className="ph-atmosphere" aria-hidden>
        <span className="ph-orb ph-orb-a" />
        <span className="ph-orb ph-orb-b" />
        <span className="ph-orb ph-orb-c" />
        <span className="ph-blob ph-blob-violet" />
        <span className="ph-blob ph-blob-blue" />
        <span className="ph-blob ph-blob-mint" />
        <span className="ph-cursor-aura" />
        <span className="ph-grain" />
      </div>

      <header className="ph-nav-wrap">
        <nav className="ph-glass ph-nav ph-rise" style={rise(0)} aria-label="Main">
          <Link to="/" className="ph-brand" aria-label="WireUp home">
            <span className="ph-inset ph-logo"><img src="/wireup-logo.png" alt="" /></span>
            <span className="ph-wordmark">WIREUP</span>
          </Link>
          <div className="ph-links">
            <Link to="/projects" className="ph-link ph-inset">Projects</Link>
            <a href={`${REPO_URL}#readme`} target="_blank" rel="noreferrer noopener" className="ph-link">Docs</a>
            <a href={`${REPO_URL}/issues`} target="_blank" rel="noreferrer noopener" className="ph-link">Community</a>
          </div>
          <button
            type="button"
            className="ph-inset ph-theme"
            onClick={toggleTheme}
            aria-label={theme === 'dark' ? 'Switch to light appearance' : 'Switch to dark appearance'}
            title={theme === 'dark' ? 'Light appearance' : 'Dark appearance'}
          >
            {theme === 'dark' ? <Moon size={17} /> : <Sun size={18} />}
          </button>
        </nav>
      </header>

      <main className="ph-main">
        <section className="ph-copy">
          <p className="ph-glass ph-kicker ph-rise" style={rise(1)}><i aria-hidden />AI Hardware Prototyping</p>

          <h1 className="ph-title" aria-label="Design, simulate and ship real circuits.">
            <span className="ph-line" aria-hidden><span style={rise(2)}>Design, simulate</span></span>
            <span className="ph-line" aria-hidden><span style={rise(3)}>and ship real</span></span>
            <span className="ph-line" aria-hidden><span style={rise(4)}><em>circuits.</em></span></span>
          </h1>

          <p className="ph-lede ph-rise" style={rise(6)}>
            Describe it in one sentence. WireUp picks the parts, wires the pins, writes the firmware, and runs it in a
            real emulator — so you find the mistakes before you solder anything.
          </p>

          <form className="ph-glass ph-composer ph-rise" style={rise(7)} onSubmit={event => { event.preventDefault(); build() }}>
            <label htmlFor="prototype-idea">Describe your circuit</label>
            <textarea
              id="prototype-idea"
              ref={textarea}
              className="ph-inset"
              aria-label="Describe your hardware prototype"
              placeholder="Build an Arduino circuit that blinks an LED and prints to the serial monitor…"
              value={prompt}
              maxLength={16000}
              onChange={event => setPrompt(event.target.value)}
              onKeyDown={event => { if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); build() } }}
            />
            <div className="ph-composer-foot">
              <button type="submit" className="ph-build" disabled={busy}>
                {busy ? <LoaderCircle size={17} className="ph-spin" /> : <ArrowUp size={17} strokeWidth={2.4} />}
                {busy ? 'Creating workspace…' : 'Build prototype'}
              </button>
              <span className="ph-hint"><kbd>Enter</kbd> to build · <kbd>Shift</kbd>+<kbd>Enter</kbd> new line</span>
            </div>
          </form>

          {error && <p role="alert" className="ph-error">{error}</p>}

          <ul className="ph-chips" aria-label="Example prompts">
            {PROMPTS.map((value, index) => (
              <li key={value}>
                <button type="button" className="ph-glass ph-chip ph-rise" style={rise(8 + index * 0.5)} onClick={() => { setPrompt(value); textarea.current?.focus() }}>
                  {value}
                </button>
              </li>
            ))}
          </ul>
        </section>

        <aside className="ph-showcase" style={rise(5)}>
          <RunCard />
        </aside>
      </main>
    </div>
  )
}
