import { useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { ArrowRight, ImagePlus, Lightbulb, LoaderCircle, PenLine, X } from 'lucide-react'
import { hardwareApi } from '@/lib/hardware'
import { projectTitle } from '@/lib/project-title'
import './prompt-home.css'

const IDEAS = [
  'Temperature display on an OLED',
  'Motion-activated night light',
  'Servo that tracks a potentiometer',
  'Traffic light with pedestrian button',
]

type Mode = 'lite' | 'pro'

/** Square-cap chip glyph from the Boxy Wireup mark. */
function ChipMark() {
  return (
    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="square" aria-hidden>
      <rect x="6" y="6" width="12" height="12" />
      <rect x="10" y="10" width="4" height="4" />
      <path d="M9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4" />
    </svg>
  )
}

export function PromptHome() {
  const [prompt, setPrompt] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [ideasOpen, setIdeasOpen] = useState(true)
  const [mode, setMode] = useState<Mode>('lite')
  const [image, setImage] = useState<File | null>(null)
  const textarea = useRef<HTMLTextAreaElement | null>(null)
  const fileInput = useRef<HTMLInputElement | null>(null)
  const navigate = useNavigate()

  const create = async (description = prompt.trim()) => {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      const project = await hardwareApi.createProject(projectTitle(description))
      navigate(`/project/${project.id}`, { state: { initialPrompt: description, mode } })
    } catch (error) {
      setError(error instanceof Error ? error.message : 'Could not create your workspace.')
      setBusy(false)
    }
  }

  const build = () => {
    if (!prompt.trim()) { textarea.current?.focus(); return }
    void create()
  }

  const empty = !prompt.trim()

  return (
    <div className="ph">
      <div className="ph-grid" aria-hidden />

      <header className="ph-top">
        <Link to="/" className="ph-mark" aria-label="WireUp home"><ChipMark /></Link>
        <Link to="/projects" className="ph-top-link">PROJECTS ↗</Link>
      </header>

      <main className="ph-main">
        <section className="ph-hero">
          <span className="ph-corner ph-corner-tl" aria-hidden />
          <span className="ph-corner ph-corner-tr" aria-hidden />
          <span className="ph-corner ph-corner-bl" aria-hidden />
          <span className="ph-corner ph-corner-br" aria-hidden />
          <p className="ph-kicker">THE START OF SOMETHING REAL</p>
          <h1 className="ph-title">WIREUP<span className="ph-dot" aria-hidden /></h1>
        </section>

        <form className="ph-form" onSubmit={event => { event.preventDefault(); build() }}>
          <textarea
            id="prototype-idea"
            ref={textarea}
            aria-label="Describe what you want to wire up"
            placeholder="What do you want to wire up?"
            value={prompt}
            maxLength={16000}
            onChange={event => setPrompt(event.target.value)}
            onKeyDown={event => { if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); build() } }}
          />
          {image && (
            <div className="ph-attachment">
              <ImagePlus size={14} aria-hidden />
              <span>{image.name}</span>
              <button type="button" aria-label="Remove image" onClick={() => setImage(null)}><X size={14} /></button>
            </div>
          )}
          <div className="ph-bar">
            <div className="ph-tools">
              <button type="button" className="ph-tool" aria-label="Show ideas" aria-pressed={ideasOpen} onClick={() => setIdeasOpen(open => !open)}>
                <Lightbulb size={20} strokeWidth={1.75} />
              </button>
              <button type="button" className="ph-tool" aria-label="Attach image" onClick={() => fileInput.current?.click()}>
                <ImagePlus size={20} strokeWidth={1.75} />
              </button>
              <button type="button" className="ph-tool" aria-label="Write" onClick={() => textarea.current?.focus()}>
                <PenLine size={20} strokeWidth={1.75} />
              </button>
              <input
                ref={fileInput}
                type="file"
                accept="image/*"
                hidden
                onChange={event => { setImage(event.target.files?.[0] ?? null); event.target.value = '' }}
              />
            </div>
            <div className="ph-send">
              <select className="ph-mode" aria-label="Mode" value={mode} onChange={event => setMode(event.target.value as Mode)}>
                <option value="lite">Lite</option>
                <option value="pro">Pro</option>
              </select>
              <button type="submit" className="ph-submit" disabled={busy || empty} aria-label="Build">
                {busy ? <LoaderCircle size={20} className="ph-spin" /> : <ArrowRight size={20} strokeWidth={2} />}
              </button>
            </div>
          </div>
        </form>

        {error && <p role="alert" className="ph-error">{error}</p>}

        {ideasOpen && (
          <ul className="ph-ideas" aria-label="Ideas">
            {IDEAS.map(value => (
              <li key={value}>
                <button type="button" onClick={() => { setPrompt(value); textarea.current?.focus() }}>{value} ↗</button>
              </li>
            ))}
          </ul>
        )}

        <p className="ph-tagline">A LITTLE SPARK. A BIG POSSIBILITY.</p>
      </main>
    </div>
  )
}
