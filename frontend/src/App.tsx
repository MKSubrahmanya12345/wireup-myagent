import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { BrowserRouter, Link, Navigate, Route, Routes, useLocation, useParams } from 'react-router-dom'
import { AndroidSimPanel } from '@/components/android-sim-panel'
import { HardwareWorkspace } from '@/components/hardware/hardware-workspace'
import { LoginPage } from '@/components/login-page'
import { PromptHome } from '@/components/prompt-home'
import { UpdateButton } from '@/components/update-button'
import { ProjectFileContent, ProjectFileList, ProjectFilesProvider, useProjectFiles } from '@/components/project-file-viewer'
import { agentUrl, apiUrl, isAgentAuthRequired, isLoginRequired } from '@/lib/api-base'
import { hardwareApi, type HardwareProjectSummary } from '@/lib/hardware'
import { sourceLanguage } from '@/lib/source-highlight'

/** Minimal project picker — the only "home" this 2D sim build needs. */
function ProjectPicker() {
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
    <main className="mx-auto max-w-3xl p-8 text-[#e7e8ea]">
      <h1 className="text-2xl font-semibold">WireUp 2D Hardware Sim</h1>
      <p className="mt-2 text-sm text-[#8f929a]">Open a project or create one to start simulating.</p>
      <div className="mt-6 flex flex-wrap gap-3">
        <Link
          to="/"
          className="rounded-lg bg-[#4a8fd9] px-4 py-2 text-sm font-medium text-white"
        >
          Describe what to build
        </Link>
      </div>
      {error && <p role="alert" className="mt-4 text-sm text-red-400">{error}</p>}
      <ul className="mt-6 space-y-2">
        {projects.map((project) => (
          <li key={project.id}>
            <Link
              to={`/project/${project.id}`}
              className="block rounded-lg border border-[#28292e] bg-[#151619] px-4 py-3 hover:border-[#4a8fd9]"
            >
              <span className="font-medium">{project.name}</span>
              <span className="ml-3 text-xs text-[#8f929a]">{project.board}</span>
            </Link>
          </li>
        ))}
      </ul>
      {!projects.length && !error && <p className="mt-6 text-sm text-[#6b6e76]">No projects yet.</p>}
    </main>
  )
}

/** The open firmware file is what Compile and Run save, configure and compile. */
function ProjectWorkspace({ initialPrompt }: { initialPrompt?: string }) {
  const { activeFile, content, loaded, dirty, saveContent } = useProjectFiles()
  const [rightView, setRightView] = useState<'files' | 'android'>('files')
  const compileSource = useMemo(() => activeFile && loaded && sourceLanguage(activeFile) === 'cpp'
    ? { path: activeFile, source: content }
    : null, [activeFile, loaded, content])
  // saveContent changes identity on save state transitions; the ref keeps the
  // callback passed to the heavy workspace stable without capturing stale data.
  const saveContentRef = useRef(saveContent)
  useEffect(() => { saveContentRef.current = saveContent }, [saveContent])
  const persistCompileSource = useCallback(async (path: string, source: string) => {
    if (sourceLanguage(path) !== 'cpp') throw new Error(`${path} is not a firmware source file.`)
    await saveContentRef.current(source, path)
  }, [])
  const rightPanelHeader = (
    <div className="hw-panel-flipper" role="tablist" aria-label="Right panel view">
      <button type="button" role="tab" aria-selected={rightView === 'files'} onClick={() => setRightView('files')}>File viewer</button>
      <button type="button" role="tab" aria-selected={rightView === 'android'} onClick={() => setRightView('android')}>Android sim</button>
    </div>
  )
  return <HardwareWorkspace
    fileListSlot={<ProjectFileList />}
    fileViewerSlot={rightView === 'files' ? <ProjectFileContent /> : <AndroidSimPanel />}
    filePanelHeaderSlot={rightPanelHeader}
    compileSource={compileSource}
    viewerDirty={dirty}
    onPersistCompileSource={persistCompileSource}
    initialPrompt={initialPrompt}
  />
}

function ProjectWorkspaceRoute() {
  const { projectId } = useParams<{ projectId: string }>()
  const location = useLocation()
  const initialPrompt = (location.state as { initialPrompt?: string } | null)?.initialPrompt

  // Same rule as wireup/frontend's AgentChat: consume the landing prompt once,
  // so a reload does not re-submit it into opencode.
  useEffect(() => {
    if (!initialPrompt) return
    const state = window.history.state as { usr?: Record<string, unknown> } | null
    if (state?.usr && 'initialPrompt' in state.usr) {
      const nextUsr = { ...state.usr }
      delete nextUsr.initialPrompt
      window.history.replaceState({ ...state, usr: nextUsr }, '')
    }
  }, [initialPrompt])

  if (!projectId) return <Navigate to="/" replace />
  return <ProjectFilesProvider projectId={projectId}><ProjectWorkspace initialPrompt={initialPrompt} /></ProjectFilesProvider>
}

/** Hosted builds default to the login page until the cookie session is valid. */
function AuthGate({ children }: { children: ReactNode }) {
  const location = useLocation()
  const agentAuth = isAgentAuthRequired()
  const backendAuth = isLoginRequired()
  const [ready, setReady] = useState(!agentAuth && !backendAuth)

  useEffect(() => {
    if (!agentAuth && !backendAuth) return
    if (location.pathname === '/login') {
      setReady(true)
      return
    }
    let active = true
    setReady(false)
    const next = encodeURIComponent(location.pathname + location.search)
    const sessionUrl = agentAuth ? agentUrl('/api/me') : apiUrl('/api/auth/me')
    const fetchSession = async () => {
      try {
        const response = await fetch(sessionUrl, { credentials: 'include' })
        if (!active) return
        if (response.ok) setReady(true)
        else window.location.replace(`/login?next=${next}`)
      } catch {
        if (active) window.location.replace(`/login?next=${next}`)
      }
    }
    void fetchSession()
    return () => { active = false }
  }, [agentAuth, backendAuth, location.pathname, location.search])

  if (!ready) {
    return <main className="p-8 text-[#8f929a]">Checking your session…</main>
  }
  return <>{children}</>
}

export default function App() {
  return (
    <BrowserRouter>
      <UpdateButton />
      <AuthGate>
        <Routes>
          <Route path="/login" element={<LoginPage />} />
          <Route path="/" element={<PromptHome />} />
          <Route path="/prompt" element={<PromptHome />} />
          <Route path="/projects" element={<ProjectPicker />} />
          <Route path="/project/:projectId" element={<ProjectWorkspaceRoute />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </AuthGate>
    </BrowserRouter>
  )
}
