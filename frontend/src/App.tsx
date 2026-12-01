import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { BrowserRouter, Navigate, Route, Routes, useLocation, useParams } from 'react-router-dom'
import { AndroidSimPanel } from '@/components/android-sim-panel'
import { HardwareWorkspace } from '@/components/hardware/hardware-workspace'
import { LoginPage } from '@/components/login-page'
import { PromptHome } from '@/components/prompt-home'
import { ProjectsPage } from '@/components/projects-page'
import { UpdateButton } from '@/components/update-button'
import { ProjectFileContent, ProjectFileList, ProjectFilesProvider, useProjectFiles } from '@/components/project-file-viewer'
import { agentUrl, apiUrl, isAgentAuthRequired, isLoginRequired } from '@/lib/api-base'
import { sourceLanguage } from '@/lib/source-highlight'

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
          <Route path="/projects" element={<ProjectsPage />} />
          <Route path="/project/:projectId" element={<ProjectWorkspaceRoute />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </AuthGate>
    </BrowserRouter>
  )
}
