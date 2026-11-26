import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode, type UIEvent } from 'react'
import { FileText, FolderOpen, RefreshCw } from 'lucide-react'
import { highlightSource, lineCount, sourceLanguage } from '@/lib/source-highlight'
import './project-file-viewer.css'

type ProjectListing = { root: string; projects: Array<{ name: string; files: string[] }> }

type ProjectFilesValue = {
  projectNames: string[]
  project: string
  setProject: (value: string) => void
  files: string[]
  activeFile: string
  setFile: (value: string) => void
  content: string
  dirty: boolean
  saving: boolean
  error: string
  loading: boolean
  refresh: () => Promise<void>
  updateContent: (value: string) => void
  saveActiveFile: () => Promise<void>
  saveContent: (value: string) => Promise<void>
}

const ProjectFilesContext = createContext<ProjectFilesValue | null>(null)

function fileUrl(project: string, file: string): string {
  const segments = file.split('/').map(encodeURIComponent).join('/')
  return `/api/project-files/${encodeURIComponent(project)}/${segments}`
}

/** Reads and writes the real WireUp project directory through Vite dev middleware. */
export function ProjectFilesProvider({ children }: { children: ReactNode }) {
  const [listing, setListing] = useState<ProjectListing | null>(null)
  const [project, setProject] = useState('')
  const [file, setFile] = useState('')
  const [savedContents, setSavedContents] = useState<Record<string, string>>({})
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)

  const refresh = useCallback(async () => {
    setLoading(true)
    setError('')
    try {
      const response = await fetch('/api/project-files', { cache: 'no-store' })
      if (!response.ok) throw new Error(`Project directory unavailable (${response.status}).`)
      const next = await response.json() as ProjectListing
      setListing(next)
      setSavedContents({})
      setProject((current) => next.projects.some((item) => item.name === current)
        ? current
        : next.projects[0]?.name ?? '')
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Unable to read the project directory.')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { void refresh() }, [refresh])

  const projectNames = useMemo(() => listing?.projects.map((item) => item.name) ?? [], [listing])
  const files = useMemo(() => listing?.projects.find((item) => item.name === project)?.files ?? [], [listing, project])
  const activeFile = files.includes(file) ? file : files.find((name) => name.endsWith('sketch.ino')) ?? files[0] ?? ''
  const fileKey = project && activeFile ? `${project}/${activeFile}` : ''
  const content = fileKey ? drafts[fileKey] ?? savedContents[fileKey] ?? '' : ''
  const dirty = fileKey ? Object.prototype.hasOwnProperty.call(drafts, fileKey) && drafts[fileKey] !== savedContents[fileKey] : false

  useEffect(() => {
    if (!fileKey) return
    const controller = new AbortController()
    void fetch(fileUrl(project, activeFile), { signal: controller.signal, cache: 'no-store' })
      .then(async (response) => {
        if (!response.ok) throw new Error(`Unable to read ${activeFile} (${response.status}).`)
        const text = await response.text()
        if (controller.signal.aborted) return
        setSavedContents((current) => ({ ...current, [fileKey]: text }))
        setError('')
      })
      .catch((reason) => {
        if (reason instanceof DOMException && reason.name === 'AbortError') return
        setError(reason instanceof Error ? reason.message : `Unable to read ${activeFile}.`)
      })
    return () => controller.abort()
  }, [activeFile, fileKey, project])

  const updateContent = useCallback((value: string) => {
    if (!fileKey) return
    setDrafts((current) => ({ ...current, [fileKey]: value }))
  }, [fileKey])

  const saveContent = useCallback(async (value: string) => {
    if (!fileKey || saving) return
    setSaving(true)
    setError('')
    setDrafts((current) => ({ ...current, [fileKey]: value }))
    try {
      const response = await fetch(fileUrl(project, activeFile), {
        method: 'PUT',
        headers: { 'Content-Type': 'text/plain; charset=utf-8' },
        body: value,
      })
      if (!response.ok) throw new Error(`Unable to save ${activeFile} (${response.status}).`)
      setSavedContents((current) => ({ ...current, [fileKey]: value }))
      setDrafts((current) => {
        const next = { ...current }
        if (next[fileKey] === value) delete next[fileKey]
        return next
      })
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : `Unable to save ${activeFile}.`)
      throw reason
    } finally {
      setSaving(false)
    }
  }, [activeFile, fileKey, project, saving])

  const saveActiveFile = useCallback(async () => {
    if (!dirty) return
    await saveContent(content)
  }, [content, dirty, saveContent])

  const value = useMemo<ProjectFilesValue>(() => ({
    projectNames, project, setProject, files, activeFile, setFile, content,
    dirty, saving, error, loading, refresh, updateContent, saveActiveFile, saveContent,
  }), [projectNames, project, files, activeFile, content, dirty, saving, error, loading, refresh, updateContent, saveActiveFile, saveContent])

  return <ProjectFilesContext.Provider value={value}>{children}</ProjectFilesContext.Provider>
}

export function useProjectFiles() {
  const value = useContext(ProjectFilesContext)
  if (!value) throw new Error('Project file components must be inside ProjectFilesProvider.')
  return value
}

/** Compact file picker shown under the catalog in the left column. */
export function ProjectFileList() {
  const { projectNames, project, setProject, files, activeFile, setFile, error, loading, refresh } = useProjectFiles()
  return (
    <div className="pfv pfv-list">
      <div className="pfv-toolbar">
        <FolderOpen size={13} />
        <select aria-label="Project" value={project} onChange={(event) => { setProject(event.target.value); setFile('') }}>
          {loading && <option value="">Reading projects…</option>}
          {!loading && !project && <option value="">No projects</option>}
          {projectNames.map((name) => <option key={name} value={name}>{name}</option>)}
        </select>
        <button type="button" aria-label="Refresh files" title="Refresh files" onClick={() => void refresh()}><RefreshCw size={12} /></button>
      </div>
      {error && <p className="pfv-error" role="alert">{error}</p>}
      {loading ? <p className="pfv-empty">Reading project files…</p> : (
        <nav className="pfv-files" aria-label="Project files">
          {files.map((name) => {
            const parts = name.split('/')
            return (
              <button key={name} type="button" className={name === activeFile ? 'active' : ''} onClick={() => setFile(name)}>
                <FileText size={11} /> {parts[parts.length - 1]}
                {parts.length > 1 && <small>{parts.slice(0, -1).join('/')}</small>}
              </button>
            )
          })}
          {!files.length && <p className="pfv-empty">No files in this project.</p>}
        </nav>
      )}
    </div>
  )
}

/** Inline editor with VSCode-dark syntax colors. Ctrl+S writes the real file. */
export function ProjectFileContent() {
  const { activeFile, content, dirty, saving, error, updateContent, saveActiveFile } = useProjectFiles()
  const language = useMemo(() => sourceLanguage(activeFile), [activeFile])
  const highlighted = useMemo(() => highlightSource(content, activeFile), [content, activeFile])
  const lines = useMemo(() => lineCount(content), [content])
  const pre = useRef<HTMLPreElement>(null)
  const gutter = useRef<HTMLDivElement>(null)

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
      event.preventDefault()
      void saveActiveFile().catch(() => { /* The error is shown in the viewer. */ })
    }
  }
  const onScroll = (event: UIEvent<HTMLTextAreaElement>) => {
    const source = event.currentTarget
    if (pre.current) {
      pre.current.scrollTop = source.scrollTop
      pre.current.scrollLeft = source.scrollLeft
    }
    if (gutter.current) gutter.current.scrollTop = source.scrollTop
  }

  return (
    <div className="pfv pfv-content-panel">
      {error && <p className="pfv-error" role="alert">{error}</p>}
      <header className="pfv-file-heading" title={activeFile}>
        <span>{activeFile || 'Select a file'}</span>
        {activeFile && language === 'cpp' && <span className="pfv-compile-badge">COMPILE SOURCE</span>}
        {activeFile && saving && <span className="pfv-save-state saving">SAVING…</span>}
        {activeFile && !saving && dirty && <span className="pfv-save-state dirty">UNSAVED · CTRL+S</span>}
        {activeFile && !saving && !dirty && content && <span className="pfv-save-state saved">SAVED</span>}
        {activeFile && <span className="pfv-language" title="Editable — press Ctrl+S to save">{language === 'text' ? 'PLAIN' : language.toUpperCase()}</span>}
      </header>
      {lines ? <div className="pfv-code">
        <div ref={gutter} className="pfv-gutter" aria-hidden="true">{Array.from({ length: lines }, (_, index) => <span key={index}>{index + 1}</span>)}</div>
        <div className="pfv-code-editor">
          <pre ref={pre} className="pfv-code-pre" aria-hidden="true"><code className={`language-${language}`} dangerouslySetInnerHTML={{ __html: highlighted }} /></pre>
          <textarea
            className="pfv-code-input"
            value={content}
            onChange={(event) => updateContent(event.target.value)}
            onKeyDown={onKeyDown}
            onScroll={onScroll}
            aria-label={`Edit ${activeFile}`}
            spellCheck={false}
            autoCapitalize="off"
            autoCorrect="off"
            wrap="off"
          />
        </div>
      </div> : <p className="pfv-empty">Choose a file on the left to edit it here.</p>}
    </div>
  )
}

/** Combined view kept for any caller that still wants both halves together. */
export function ProjectFileViewer() {
  return <div className="pfv-combined"><ProjectFileList /><ProjectFileContent /></div>
}
