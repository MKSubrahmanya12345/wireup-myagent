import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode, type UIEvent } from 'react'
import { FileText, FolderOpen, RefreshCw } from 'lucide-react'
import { hardwareApi, HardwareApiError, type HardwareProject, type ProjectFileListing } from '@/lib/hardware'
import { highlightSource, lineCount, sourceLanguage } from '@/lib/source-highlight'
import './project-file-viewer.css'

type ProjectFilesValue = {
  project: string
  files: string[]
  activeFile: string
  setFile: (value: string) => void
  content: string
  loaded: boolean
  dirty: boolean
  saving: boolean
  error: string
  loading: boolean
  refresh: () => Promise<void>
  updateContent: (value: string) => void
  saveActiveFile: () => Promise<void>
  saveContent: (value: string, path?: string) => Promise<void>
}

const ProjectFilesContext = createContext<ProjectFilesValue | null>(null)

/** Reads and writes the project's wireup-files directory through the authenticated backend. */
export function ProjectFilesProvider({ projectId, children }: { projectId: string; children: ReactNode }) {
  const [listing, setListing] = useState<ProjectFileListing | null>(null)
  const [file, setFile] = useState('')
  const [savedContents, setSavedContents] = useState<Record<string, string>>({})
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const projectMeta = useRef<HardwareProject | null>(null)
  const requestEpoch = useRef(0)
  const listingRef = useRef(listing)
  const savedContentsRef = useRef(savedContents)
  const draftsRef = useRef(drafts)
  const savingRef = useRef(saving)
  const activeFileRef = useRef('')

  const refresh = useCallback(async () => {
    const epoch = ++requestEpoch.current
    setLoading(true)
    setError('')
    try {
      // The backend creates/migrates the folder and keeps the firmware mirror in sync.
      const meta = await hardwareApi.getProject(projectId)
      const next = await hardwareApi.listProjectFiles(projectId)
      if (epoch !== requestEpoch.current) return
      projectMeta.current = meta
      setListing(next)
      setSavedContents({})
      setDrafts({})
      setFile('')
    } catch (reason) {
      if (epoch === requestEpoch.current) setError(reason instanceof Error ? reason.message : 'Unable to read the project directory.')
    } finally {
      if (epoch === requestEpoch.current) setLoading(false)
    }
  }, [projectId])

  useEffect(() => { void refresh() }, [refresh])

  // The agent edits files on disk from its own PTY. Keep the viewer in sync
  // without clobbering unsaved user edits.
  useEffect(() => {
    const timer = setInterval(() => {
      if (document.hidden || savingRef.current || Object.keys(draftsRef.current).length) return
      void (async () => {
        try {
          const next = await hardwareApi.listProjectFiles(projectId)
          const previous = listingRef.current
          if (!previous || next.files.join('\0') !== previous.files.join('\0')) {
            projectMeta.current = await hardwareApi.getProject(projectId)
            setListing(next)
          }
          const currentFile = activeFileRef.current
          if (!currentFile) return
          const key = `${projectId}/${currentFile}`
          const text = await hardwareApi.readProjectFile(projectId, currentFile)
          if (text !== savedContentsRef.current[key]) {
            setSavedContents(current => ({ ...current, [key]: text }))
          }
        } catch {
          // Best-effort sync only; the manual Refresh button still exists.
        }
      })()
    }, 3000)
    return () => clearInterval(timer)
  }, [projectId])

  const project = projectId
  const files = useMemo(() => listing?.files ?? [], [listing])
  const activeFile = files.includes(file) ? file
    : files.find((name) => name === projectMeta.current?.firmware?.filename)
    ?? files.find((name) => name.endsWith('sketch.ino')) ?? files[0] ?? ''
  useEffect(() => {
    listingRef.current = listing
    savedContentsRef.current = savedContents
    draftsRef.current = drafts
    savingRef.current = saving
    activeFileRef.current = activeFile
  }, [listing, savedContents, drafts, saving, activeFile])
  const fileKey = project && activeFile ? `${project}/${activeFile}` : ''
  const content = fileKey ? drafts[fileKey] ?? savedContents[fileKey] ?? '' : ''
  const loaded = Boolean(fileKey && Object.prototype.hasOwnProperty.call(savedContents, fileKey))
  const dirty = fileKey ? Object.prototype.hasOwnProperty.call(drafts, fileKey) && drafts[fileKey] !== savedContents[fileKey] : false

  useEffect(() => {
    if (!fileKey) return
    const controller = new AbortController()
    void hardwareApi.readProjectFile(projectId, activeFile, { signal: controller.signal })
      .then((text) => {
        if (controller.signal.aborted) return
        setSavedContents((current) => ({ ...current, [fileKey]: text }))
        setError('')
      })
      .catch((reason) => {
        if (reason instanceof DOMException && reason.name === 'AbortError') return
        setError(reason instanceof Error ? reason.message : `Unable to read ${activeFile}.`)
      })
    return () => controller.abort()
  }, [activeFile, fileKey, projectId])

  const updateContent = useCallback((value: string) => {
    if (!fileKey) return
    setDrafts((current) => ({ ...current, [fileKey]: value }))
  }, [fileKey])

  const saveContent = useCallback(async (value: string, path = activeFile) => {
    if (!projectId || !path) throw new Error('Select a file before saving.')
    if (saving) throw new Error('A save is already in progress.')
    const key = `${projectId}/${path}`
    const setFirmware = sourceLanguage(path) === 'cpp'
    setSaving(true)
    setError('')
    setDrafts((current) => ({ ...current, [key]: value }))
    try {
      let meta = projectMeta.current ?? await hardwareApi.getProject(projectId)
      let result
      try {
        result = await hardwareApi.writeProjectFile(projectId, path, value, meta.revision, setFirmware)
      } catch (reason) {
        // A concurrent agent edit can move the revision between read and save.
        // Rebase once, then fail visibly instead of reporting a false SAVED.
        if (!(reason instanceof HardwareApiError && reason.status === 409)) throw reason
        meta = await hardwareApi.getProject(projectId)
        projectMeta.current = meta
        result = await hardwareApi.writeProjectFile(projectId, path, value, meta.revision, setFirmware)
      }
      projectMeta.current = result.project
      setSavedContents((current) => ({ ...current, [key]: value }))
      setDrafts((current) => {
        const next = { ...current }
        if (next[key] === value) delete next[key]
        return next
      })
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : `Unable to save ${path}.`)
      throw reason
    } finally {
      setSaving(false)
    }
  }, [activeFile, projectId, saving])

  const saveActiveFile = useCallback(async () => {
    if (!dirty) return
    await saveContent(content, activeFile)
  }, [activeFile, content, dirty, saveContent])

  const value = useMemo<ProjectFilesValue>(() => ({
    project, files, activeFile, setFile, content, loaded,
    dirty, saving, error, loading, refresh, updateContent, saveActiveFile, saveContent,
  }), [project, files, activeFile, content, loaded, dirty, saving, error, loading, refresh, updateContent, saveActiveFile, saveContent])

  return <ProjectFilesContext.Provider value={value}>{children}</ProjectFilesContext.Provider>
}

export function useProjectFiles() {
  const value = useContext(ProjectFilesContext)
  if (!value) throw new Error('Project file components must be inside ProjectFilesProvider.')
  return value
}

/** Compact file picker shown under the catalog in the left column. */
export function ProjectFileList() {
  const { project, files, activeFile, setFile, error, loading, refresh } = useProjectFiles()
  return (
    <div className="pfv pfv-list">
      <div className="pfv-toolbar">
        <FolderOpen size={13} />
        <code className="pfv-project-id" title={project}>{project || 'No project'}</code>
        <span className="pfv-folder-label">wireup-files</span>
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
  // The textarea shows every keystroke immediately; Prism runs after a short idle
  // so typing a large sketch does not re-tokenize the whole file per character.
  const [highlighted, setHighlighted] = useState(() => highlightSource(content, activeFile))
  useEffect(() => {
    const timer = setTimeout(() => setHighlighted(highlightSource(content, activeFile)), 120)
    return () => clearTimeout(timer)
  }, [content, activeFile])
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
