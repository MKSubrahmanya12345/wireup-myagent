import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { ArrowUp, LoaderCircle } from 'lucide-react'
import { hardwareApi } from '@/lib/hardware'
import { projectTitle } from '@/lib/project-title'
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
  { label: 'compile', text: 'placing Arduino Uno + LED' },
  { label: 'wire', text: 'wiring D13 -> 220R -> LED' },
  { label: 'build', text: 'compiling firmware... ok' },
  { label: 'verify', text: "emulator: serial 'blink' x3 verified" },
]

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

/** A looping "agent run" transcript, typed out character by character. */
function RunTerminal() {
  const reduced = usePrefersReducedMotion()
  const [visible, setVisible] = useState(0)
  const [typed, setTyped] = useState('')

  useEffect(() => {
    if (reduced) return
    let timer: ReturnType<typeof setTimeout>
    const line = RUN_LINES[visible]
    if (!line) {
      timer = setTimeout(() => { setVisible(0); setTyped('') }, 2200)
      return () => clearTimeout(timer)
    }
    if (typed.length < line.text.length) {
      timer = setTimeout(() => setTyped(line.text.slice(0, typed.length + 1)), 22)
    } else {
      timer = setTimeout(() => { setVisible(value => value + 1); setTyped('') }, 420)
    }
    return () => clearTimeout(timer)
  }, [typed, visible, reduced])

  const done = visible >= RUN_LINES.length || reduced

  return (
    <div className="rounded-2xl border-2 border-black bg-[#F7FBF8] shadow-[6px_6px_0_0_#111111]">
      <div className="flex items-center gap-2 border-b-2 border-black bg-[#D3EAD8] px-3 py-2">
        <span className="size-2.5 rounded-full border-2 border-black bg-[#FF8A6B]" />
        <span className="size-2.5 rounded-full border-2 border-black bg-[#FFD84D]" />
        <span className="size-2.5 rounded-full border-2 border-black bg-[#7EE081]" />
        <span className="ml-2 font-mono text-[11px] font-bold uppercase tracking-[0.14em] text-black">agent run</span>
      </div>
      <div className="landing-terminal-body min-h-[204px] p-4 font-mono text-[12.5px] leading-7 text-[#111C15] sm:text-[13px]">
        {RUN_LINES.map((line, index) => {
          const live = !reduced && index === visible
          const doneAlready = reduced || index < visible
          return (
            <p key={line.label} className={`flex gap-2 ${live ? 'landing-tick' : ''} ${doneAlready || live ? '' : 'text-[#44614D]'}`}>
              <span className="shrink-0 text-[#526E5B]">{String(index + 1).padStart(2, '0')}</span>
              <span className={`shrink-0 uppercase tracking-[0.08em] ${doneAlready || live ? 'text-[#1B6B3A] font-semibold' : 'text-[#526E5B]'}`}>{line.label}</span>
              <span className="min-w-0 break-words">
                {live ? typed : line.text}
                {live && <span className="landing-caret" />}
              </span>
            </p>
          )
        })}
        {done && (
          <p className="mt-1 flex h-7 items-center gap-2 font-bold text-[#1B6B3A]">
            <span className="grid size-4 place-items-center rounded-sm border-2 border-black bg-[#7EE081] text-[9px] leading-none text-black">OK</span>
            4/4 steps · ready to open
          </p>
        )}
      </div>
    </div>
  )
}

export function PromptHome() {
  const [prompt, setPrompt] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const textarea = useRef<HTMLTextAreaElement | null>(null)
  const navigate = useNavigate()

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

  return (
    <div className="relative min-h-svh bg-[#E8F3EA] font-sans text-[#111C15]">
      <header className="sticky top-0 z-20 border-b-2 border-black bg-[#D3EAD8]/95 backdrop-blur-sm">
        <div className="mx-auto flex max-w-6xl items-center justify-between gap-3 px-5 py-4 sm:px-8">
          <Link to="/" className="flex items-center gap-3" aria-label="WireUp home">
            <span className="grid size-9 place-items-center rounded-md border-2 border-black bg-white font-mono text-sm font-black">W</span>
            <span className="font-mono text-xl font-bold tracking-[0.08em]">WIREUP</span>
          </Link>
          <Link to="/projects" className="rounded-md border-2 border-black bg-[#F7FBF8] px-3 py-1.5 font-mono text-[10px] font-black uppercase tracking-[0.1em]">Projects</Link>
        </div>
      </header>

      <main className="mx-auto max-w-6xl px-5 pb-16 sm:px-8">
        <section className="grid items-start gap-10 pt-12 lg:grid-cols-[1.02fr_0.98fr] lg:items-center lg:gap-14 lg:pt-16">
          <div>
            <p className="font-mono text-[11px] font-bold uppercase tracking-[0.2em] text-[#1B6B3A]">AI hardware prototyping</p>
            <h1 className="mt-4 font-mono text-[2.05rem] font-bold leading-[1.1] tracking-[-0.01em] sm:text-[2.6rem] lg:text-[2.9rem]">
              Design, simulate and ship real circuits.
            </h1>
            <p className="mt-5 max-w-xl text-[17px] leading-[1.7] text-[#1E2E23] lg:text-[18px]">
              Describe it in one sentence. WireUp picks the parts, wires the pins, writes the firmware, and runs it in a
              real emulator — so you find the mistakes before you solder anything.
            </p>

            <form
              onSubmit={event => { event.preventDefault(); build() }}
              className="mt-7 rounded-xl border-2 border-black bg-[#C8E6CF] p-3 shadow-[6px_6px_0_0_#111111]"
            >
              <label htmlFor="prototype-idea" className="mb-2 block font-mono text-[11px] font-bold uppercase tracking-[0.16em] text-[#2B4633]">
                Describe your circuit
              </label>
              <textarea
                id="prototype-idea"
                ref={textarea}
                aria-label="Describe your hardware prototype"
                placeholder="Build an Arduino circuit that blinks an LED and prints to the serial monitor…"
                value={prompt}
                maxLength={16000}
                onChange={event => setPrompt(event.target.value)}
                onKeyDown={event => { if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); build() } }}
                className="min-h-[104px] w-full resize-y rounded-lg border-2 border-black bg-[#F7FBF8] p-3 text-[16px] leading-[1.6] text-[#111C15] outline-none placeholder:text-[#526E5B] focus:ring-2 focus:ring-black focus:ring-offset-2 focus:ring-offset-[#C8E6CF]"
              />
              <div className="mt-3 flex flex-wrap items-center justify-between gap-3">
                <span className="font-mono text-[10px] uppercase tracking-[0.14em] text-[#2B4633]">Enter to build · Shift+Enter for a new line</span>
                <button
                  type="submit"
                  disabled={busy}
                  className="flex items-center gap-2 rounded-lg border-2 border-black bg-[#7EE081] px-4 py-2.5 text-[15px] font-bold text-black shadow-[3px_3px_0_0_#111111] transition-transform hover:-translate-y-0.5 hover:bg-[#6BD66E] active:translate-y-0 active:shadow-none disabled:opacity-70"
                >
                  {busy ? <LoaderCircle size={17} className="animate-spin" /> : <ArrowUp size={17} />}
                  Build prototype
                </button>
              </div>
            </form>

            {error && <p role="alert" className="mt-4 rounded-lg border-2 border-red-700 bg-red-50 p-3 text-sm font-semibold text-red-900">{error}</p>}

            <ul className="mt-4 flex flex-wrap gap-2" aria-label="Example prompts">
              {PROMPTS.map(value => (
                <li key={value}>
                  <button
                    onClick={() => { setPrompt(value); textarea.current?.focus() }}
                    className="rounded-md border-2 border-black bg-[#F7FBF8] px-3 py-1.5 text-left text-[13px] font-medium hover:bg-white"
                  >
                    {value}
                  </button>
                </li>
              ))}
            </ul>
          </div>

          <div className="lg:sticky lg:top-6">
            <RunTerminal />
            <p className="mt-3 font-mono text-[10px] uppercase tracking-[0.14em] text-[#44614D]">A real run — AVR8js on the board you pick</p>
          </div>
        </section>
      </main>
    </div>
  )
}
