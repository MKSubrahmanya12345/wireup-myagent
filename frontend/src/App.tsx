import { useCallback, useEffect, useState } from 'react'
import { BrowserRouter, Link, Navigate, Route, Routes, useNavigate, useParams } from 'react-router-dom'
import { AndroidSimPanel } from '@/components/android-sim-panel'
import { HardwareWorkspace } from '@/components/hardware/hardware-workspace'
import { ProjectFileContent, ProjectFileList, ProjectFilesProvider, useProjectFiles } from '@/components/project-file-viewer'
import { hardwareApi, type HardwareProjectSummary } from '@/lib/hardware'
import { sourceLanguage } from '@/lib/source-highlight'

/** Minimal project picker — the only "home" this 2D sim build needs. */
function ProjectPicker() {
  const [projects, setProjects] = useState<HardwareProjectSummary[]>([])
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const navigate = useNavigate()

  useEffect(() => {
    const controller = new AbortController()
    hardwareApi.listProjects({ signal: controller.signal })
      .then(({ projects }) => setProjects(projects))
      .catch((reason: Error) => setError(reason.message))
    return () => controller.abort()
  }, [])

  async function createProject() {
    setBusy(true)
    setError('')
    try {
      const project = await hardwareApi.createProject('Untitled circuit')
      navigate(`/project/${project.id}`)
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Unable to create a project.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <main className="mx-auto max-w-3xl p-8 text-[#e7e8ea]">
      <h1 className="text-2xl font-semibold">WireUp 2D Hardware Sim</h1>
      <p className="mt-2 text-sm text-[#8f929a]">Open a project or create one to start simulating.</p>
      <div className="mt-6 flex flex-wrap gap-3">
        <button
          type="button"
          disabled={busy}
          onClick={() => void createProject()}
          className="rounded-lg bg-[#4a8fd9] px-4 py-2 text-sm font-medium text-white disabled:opacity-50"
        >
          {busy ? 'Creating…' : 'New project'}
        </button>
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
function ProjectWorkspace() {
  const { activeFile, content, loaded, dirty, saveContent } = useProjectFiles()
  const [rightView, setRightView] = useState<'files' | 'android'>('files')
  const compileSource = activeFile && loaded && sourceLanguage(activeFile) === 'cpp'
    ? { path: activeFile, source: content }
    : null
  const persistCompileSource = useCallback(async (path: string, source: string) => {
    if (sourceLanguage(path) !== 'cpp') throw new Error(`${path} is not a firmware source file.`)
    await saveContent(source, path)
  }, [saveContent])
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
  />
}

function ProjectWorkspaceRoute() {
  const { projectId } = useParams<{ projectId: string }>()
  if (!projectId) return <Navigate to="/" replace />
  return <ProjectFilesProvider projectId={projectId}><ProjectWorkspace /></ProjectFilesProvider>
}

export default function App() {
  return (
    <BrowserRouter>
      <Routes>
        <Route path="/" element={<ProjectPicker />} />
        <Route path="/projects" element={<ProjectPicker />} />
        <Route path="/project/:projectId" element={<ProjectWorkspaceRoute />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </BrowserRouter>
  )
}
