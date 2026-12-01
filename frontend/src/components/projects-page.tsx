import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { ArrowRight } from 'lucide-react'
import { hardwareApi, type HardwareProjectSummary } from '@/lib/hardware'
import './prompt-home.css'
import './projects-page.css'

/** Square-cap chip glyph, shared with the prompt page mark. */
function ChipMark() {
  return (
    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="square" aria-hidden>
      <rect x="6" y="6" width="12" height="12" />
      <rect x="10" y="10" width="4" height="4" />
      <path d="M9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4" />
    </svg>
  )
}

export function ProjectsPage() {
  const [projects, setProjects] = useState<HardwareProjectSummary[]>([])
  const [error, setError] = useState('')

  useEffect(() => {
    const controller = new AbortController()
    hardwareApi.listProjects({ signal: controller.signal })
      .then(({ projects }) => setProjects(projects))
      .catch((reason: Error) => setError(reason.message))
    return () => controller.abort()
  }, [])

  return (
    <div className="ph pp">
      <div className="ph-grid" aria-hidden />

      <header className="ph-top">
        <Link to="/" className="ph-mark" aria-label="WireUp home"><ChipMark /></Link>
        <Link to="/" className="ph-top-link">NEW PROJECT ↗</Link>
      </header>

      <main className="pp-main">
        <section className="pp-head">
          <p className="pp-kicker">YOUR WORKSPACE</p>
          <h1>PROJECTS<span className="ph-dot" aria-hidden /></h1>
          <p className="pp-sub">Open a saved build or describe something new to wire up.</p>
        </section>

        {error && <p role="alert" className="pp-error">{error}</p>}

        <div className="pp-grid">
          {projects.map((project) => (
            <Link key={project.id} to={`/project/${project.id}`} className="pp-box">
              <span className="pp-corner pp-corner-tl" aria-hidden />
              <span className="pp-corner pp-corner-br" aria-hidden />
              <span className="pp-box-label">PROJECT</span>
              <h2>{project.name}</h2>
              <p>{project.board || 'No board selected'}</p>
              <span className="pp-box-foot">OPEN <ArrowRight size={13} aria-hidden /></span>
            </Link>
          ))}
          <Link to="/" className="pp-box pp-box-new">
            <span className="pp-corner pp-corner-tl" aria-hidden />
            <span className="pp-corner pp-corner-br" aria-hidden />
            <span className="pp-box-label">NEW</span>
            <h2>Describe what to build</h2>
            <p>Start a fresh project from a prompt.</p>
            <span className="pp-box-foot">CREATE <ArrowRight size={13} aria-hidden /></span>
          </Link>
        </div>

        {!projects.length && !error && <p className="pp-empty">No saved projects yet. Create your first one above.</p>}
      </main>
    </div>
  )
}
