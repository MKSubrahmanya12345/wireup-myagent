import { useEffect, useMemo, useState } from 'react'
import { Box, Cable, CheckCircle2, Copy, FlaskConical, Play, Plus, RefreshCw, Save, Settings2, Sparkles, Trash2, TriangleAlert, Wand2, Zap } from 'lucide-react'
import { prototypeApi, type PhysicalPrototype, type PrototypeMapping, type PrototypeRun, type PrototypeTemplate } from '../../lib/prototypes'
import './physics-prototype-panel.css'

type Props = {
  projectId: string | null
  projectName?: string
  board?: string
  onNotice?: (message: string) => void
  onError?: (message: string) => void
}

const adapterPresets = {
  mock: { type: 'mock', config: {} },
  'velxio-mcp': { type: 'velxio-mcp', config: { endpoint: 'http://127.0.0.1:8787/mcp', transport: 'mcp', notes: 'Velxio physics sim bridge' } },
  'webots-mcp': { type: 'webots-mcp', config: { endpoint: 'http://127.0.0.1:8765/mcp', transport: 'mcp' } },
  'gazebo-mcp': { type: 'gazebo-mcp', config: { endpoint: 'http://127.0.0.1:8766/mcp', transport: 'mcp' } },
  'http-bridge': { type: 'http-bridge', config: { endpoint: 'http://127.0.0.1:9000/bridge', transport: 'http' } },
  'custom-mcp': { type: 'custom-mcp', config: { endpoint: '', transport: 'mcp' } },
} as const

const scenarioPresets: Record<string, any> = {
  'RC drive': { duration_s: 3, objective: 'Drive forward, turn, stop', controller: 'android-app', network: 'wifi' },
  'Obstacle stop': { duration_s: 5, objective: 'Drive forward until distance sensor detects obstacle then stop', expect: 'stop_on_obstacle' },
  'Servo sweep': { duration_s: 4, objective: 'Sweep actuator through min/center/max positions' },
}

function emptyMapping(): PrototypeMapping { return { signal: '', target: '', target_type: 'actuator', transform: {}, notes: '' } }

export function PhysicsPrototypePanel({ projectId, projectName, board, onNotice, onError }: Props) {
  const [templates, setTemplates] = useState<PrototypeTemplate[]>([])
  const [prototypes, setPrototypes] = useState<PhysicalPrototype[]>([])
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [runs, setRuns] = useState<PrototypeRun[]>([])
  const [busy, setBusy] = useState<string | null>(null)
  const [createTemplate, setCreateTemplate] = useState('rc-car')
  const [createName, setCreateName] = useState('')
  const [mappings, setMappings] = useState<PrototypeMapping[]>([])
  const [sceneDraft, setSceneDraft] = useState('{}')
  const [adapterType, setAdapterType] = useState<string>('mock')
  const [adapterEndpoint, setAdapterEndpoint] = useState('')
  const [adapterJson, setAdapterJson] = useState('{}')
  const [showAdvanced, setShowAdvanced] = useState(false)
  const [scenarioDraft, setScenarioDraft] = useState(JSON.stringify(scenarioPresets['RC drive'], null, 2))

  const selected = useMemo(() => prototypes.find(p => p.id === selectedId) ?? null, [prototypes, selectedId])
  const selectedTemplate = useMemo(() => templates.find(t => t.id === (selected?.template || createTemplate)), [templates, selected?.template, createTemplate])

  const load = async (keepSelection = true) => {
    if (!projectId) { setPrototypes([]); setSelectedId(null); setRuns([]); return }
    const [tpl, list] = await Promise.all([prototypeApi.templates(), prototypeApi.list(projectId)])
    setTemplates(tpl.templates)
    setPrototypes(list.prototypes)
    const nextId = keepSelection && selectedId && list.prototypes.some(p => p.id === selectedId) ? selectedId : (list.prototypes[0]?.id ?? null)
    setSelectedId(nextId)
    if (nextId) setRuns((await prototypeApi.listRuns(nextId)).runs)
    else setRuns([])
  }

  useEffect(() => { void load(false).catch(e => onError?.(String(e))) }, [projectId]) // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!selected) return
    setMappings((selected.mappings || []).map(m => ({ ...emptyMapping(), ...m, transform: m.transform || {} })))
    setSceneDraft(JSON.stringify(selected.scene ?? {}, null, 2))
    const adapter = selected.adapter || { type: 'mock', config: {} }
    setAdapterType(String(adapter.type || 'mock'))
    setAdapterEndpoint(String((adapter.config as any)?.endpoint || ''))
    setAdapterJson(JSON.stringify(adapter, null, 2))
  }, [selected?.id]) // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => { if (selectedId) void prototypeApi.listRuns(selectedId).then(r => setRuns(r.runs)).catch(() => {}) }, [selectedId])

  const act = async (label: string, fn: () => Promise<void>) => {
    setBusy(label)
    try { await fn() } catch (e) { onError?.(e instanceof Error ? e.message : String(e)) } finally { setBusy(null) }
  }

  const create = () => act('Creating prototype', async () => {
    if (!projectId) return
    const proto = await prototypeApi.create({ project_id: projectId, name: createName || undefined, template: createTemplate })
    onNotice?.(`Physical prototype "${proto.name}" created.`)
    setCreateName('')
    await load(false)
    setSelectedId(proto.id)
    setRuns((await prototypeApi.listRuns(proto.id)).runs)
  })

  const save = () => act('Saving prototype', async () => {
    if (!selected) return
    let scene: any = {}
    let adapter: any = {}
    try { scene = JSON.parse(sceneDraft || '{}') } catch { throw new Error('Scene JSON is invalid.') }
    try { adapter = JSON.parse(adapterJson || '{}') } catch { throw new Error('Adapter JSON is invalid.') }
    adapter.type = adapterType || adapter.type || 'mock'
    adapter.config = { ...(adapter.config || {}), ...(adapterEndpoint ? { endpoint: adapterEndpoint } : {}) }
    const cleanedMappings = mappings.filter(m => m.signal && m.target).map(m => ({ ...m, transform: m.transform || {} }))
    const updated = await prototypeApi.update(selected.id, { mappings: cleanedMappings, scene, adapter, status: 'ready' })
    onNotice?.(`Saved prototype "${updated.name}".`)
    await load(true)
  })

  const refreshManifest = () => act('Refreshing manifest', async () => {
    if (!selected) return
    await prototypeApi.refreshManifest(selected.id)
    onNotice?.('Prototype manifest refreshed from the latest project revision.')
    await load(true)
  })

  const suggest = () => act('Suggesting mappings', async () => {
    if (!selected) return
    const res = await prototypeApi.suggestMappings(selected.id)
    setMappings((res.mappings || []).map(m => ({ ...emptyMapping(), ...m })))
    onNotice?.(`Suggested ${res.mappings.length} mapping(s). Review and save.`)
  })

  const remove = () => act('Deleting prototype', async () => {
    if (!selected) return
    if (!confirm(`Delete prototype "${selected.name}"? This removes its run history.`)) return
    await prototypeApi.remove(selected.id)
    onNotice?.(`Deleted prototype "${selected.name}".`)
    await load(false)
  })

  const run = () => act('Running prototype', async () => {
    if (!selected) return
    let scenario: any = {}
    let adapter: any = {}
    try { scenario = JSON.parse(scenarioDraft || '{}') } catch { throw new Error('Scenario JSON is invalid.') }
    try { adapter = JSON.parse(adapterJson || '{}') } catch { throw new Error('Adapter JSON is invalid.') }
    adapter.type = adapterType || adapter.type || 'mock'
    adapter.config = { ...(adapter.config || {}), ...(adapterEndpoint ? { endpoint: adapterEndpoint } : {}) }
    const result = await prototypeApi.run(selected.id, { scenario, inputs: {}, assertions: [], adapter_override: adapter })
    onNotice?.(result.status === 'pending_bridge' ? 'Bridge run prepared. Use the contract with your physics adapter/OpenCode.' : `Prototype run ${result.status}.`)
    setRuns((await prototypeApi.listRuns(selected.id)).runs)
    await load(true)
  })

  const copyMcpHint = async () => {
    const hint = selected
      ? `Use WireUp MCP tools: read_physical_prototype(prototype_id="${selected.id}"), update_physical_prototype(...), run_physical_prototype(prototype_id="${selected.id}", scenario=${scenarioDraft}). For external physics, configure adapter and complete via complete_prototype_run.`
      : 'Use WireUp MCP tools: list_prototype_templates, create_physical_prototype, export_prototype_manifest, run_physical_prototype.'
    await navigator.clipboard.writeText(hint)
    onNotice?.('MCP/OpenCode hint copied.')
  }

  const manifest = selected?.manifest
  const signals = (manifest?.signals ?? []) as Array<Record<string, any>>
  const slots = selectedTemplate?.slots ?? []
  const slotCoverage = slots.map(slot => ({ ...slot, mapped: mappings.some(m => m.target === slot.id) }))

  return <div className="pp-panel">
    <div className="pp-hero">
      <div>
        <div className="pp-eyebrow"><Box size={14} /> Physical Prototype / Physics Bridge</div>
        <h2>Turn your circuit into a testable physical prototype</h2>
        <p>Export a sim-agnostic manifest, map electrical signals to physical actuators/sensors, configure a mock or external physics adapter (Webots/Gazebo/Velxio/custom MCP), and run scenarios from UI or OpenCode.</p>
      </div>
      <div className="pp-hero-stats">
        <div><span>Project</span><strong>{projectName || 'No project'}</strong></div>
        <div><span>Board</span><strong>{board || '—'}</strong></div>
        <div><span>Prototypes</span><strong>{prototypes.length}</strong></div>
      </div>
    </div>

    {!projectId && <div className="pp-empty"><TriangleAlert size={18} /><p>Select a project to create a physical prototype.</p></div>}

    {projectId && <div className="pp-grid">
      <section className="pp-card">
        <header><h3><Plus size={15} /> Create prototype</h3></header>
        <label className="pp-field"><span>Name</span><input value={createName} placeholder={`${projectName || 'Project'} physics`} onChange={e => setCreateName(e.target.value)} /></label>
        <label className="pp-field"><span>Template</span>
          <select value={createTemplate} onChange={e => setCreateTemplate(e.target.value)}>
            {templates.map(t => <option key={t.id} value={t.id}>{t.name}</option>)}
          </select>
        </label>
        <div className="pp-template-list">
          {templates.map(t => <button key={t.id} type="button" className={`pp-template ${createTemplate === t.id ? 'active' : ''}`} onClick={() => setCreateTemplate(t.id)}>
            <strong>{t.name}</strong><span>{t.description}</span>
          </button>)}
        </div>
        <button className="pp-primary" disabled={!!busy} onClick={() => void create()}><Plus size={14} />{busy === 'Creating prototype' ? 'Creating…' : 'Create prototype'}</button>

        <div className="pp-list">
          <div className="pp-list-head"><h4>Existing prototypes</h4><button className="pp-ghost" onClick={() => void load(true)}><RefreshCw size={13} /></button></div>
          {prototypes.length === 0 && <p className="pp-muted">No prototypes yet. Create one from the current project.</p>}
          {prototypes.map(p => <button key={p.id} className={`pp-proto-item ${selectedId === p.id ? 'active' : ''}`} onClick={() => setSelectedId(p.id)}>
            <div><strong>{p.name}</strong><span>{p.template} · {p.status}</span></div>
            <span className={`pp-status pp-status-${p.status}`}>{p.status}</span>
          </button>)}
        </div>
      </section>

      <section className="pp-card pp-main">
        {!selected && <div className="pp-empty"><Box size={18} /><p>Create or select a prototype to configure mappings and run physics tests.</p></div>}
        {selected && <>
          <header className="pp-main-head">
            <div>
              <h3><FlaskConical size={15} /> {selected.name}</h3>
              <p>Template: <b>{selected.template}</b> · Status: <b>{selected.status}</b> · Manifest rev {String(manifest?.project_revision ?? '—')} · {signals.length} signals</p>
            </div>
            <div className="pp-actions">
              <button className="pp-ghost" onClick={() => void copyMcpHint()}><Copy size={14} /> MCP hint</button>
              <button className="pp-ghost" disabled={!!busy} onClick={() => void refreshManifest()}><RefreshCw size={14} /> Refresh</button>
              <button className="pp-ghost pp-danger" disabled={!!busy} onClick={() => void remove()}><Trash2 size={14} /></button>
              <button className="pp-primary" disabled={!!busy} onClick={() => void save()}><Save size={14} /> Save</button>
            </div>
          </header>

          <div className="pp-block pp-callout">
            <div><strong>OpenCode / MCP ready</strong><p>Tools: <code>export_prototype_manifest</code>, <code>create_physical_prototype</code>, <code>suggest_prototype_mappings</code>, <code>run_physical_prototype</code>, <code>complete_prototype_run</code>. External adapters receive a bridge contract and can report back.</p></div>
          </div>

          <div className="pp-subgrid">
            <div className="pp-block">
              <div className="pp-block-head"><h4><Cable size={14} /> Inferred signals</h4><span>{signals.length} signals</span></div>
              <div className="pp-signal-list">
                {signals.length === 0 && <p className="pp-muted">No signals inferred yet. Wire components in the circuit and refresh manifest.</p>}
                {signals.slice(0, 30).map((s, i) => <div key={`${s.name}-${i}`} className="pp-signal">
                  <div><strong>{String(s.name)}</strong><span>{String(s.component_id || '')} · {String(s.pin || '')}</span></div>
                  <div className="pp-signal-meta"><code>{String(s.direction)}</code><code>{String(s.signal_type)}</code></div>
                </div>)}
              </div>
            </div>

            <div className="pp-block">
              <div className="pp-block-head"><h4><Settings2 size={14} /> Template slots / control</h4><span>{slotCoverage.filter(s => s.mapped).length}/{slots.length} mapped</span></div>
              <div className="pp-signal-list">
                {slots.length === 0 && <p className="pp-muted">Generic template: add any targets you need.</p>}
                {slotCoverage.map(slot => <div key={slot.id} className="pp-signal">
                  <div><strong>{slot.id}</strong><span>{slot.description}</span></div>
                  <div className="pp-signal-meta"><code>{slot.type}</code><code className={slot.mapped ? 'pp-ok' : slot.required ? 'pp-warn' : ''}>{slot.mapped ? 'mapped' : slot.required ? 'required' : 'optional'}</code></div>
                </div>)}
                {((manifest as any)?.control_interfaces || []).map((iface: any, i: number) => <div key={`iface-${i}`} className="pp-signal">
                  <div><strong>{String(iface.type)} control</strong><span>{String(iface.notes || iface.protocol || '')}</span></div>
                  <div className="pp-signal-meta"><code>{String(iface.protocol || 'interface')}</code></div>
                </div>)}
              </div>
            </div>
          </div>

          <div className="pp-block">
            <div className="pp-block-head"><h4><Wand2 size={14} /> Signal mappings</h4><div className="pp-actions"><button className="pp-ghost" onClick={() => void suggest()} disabled={!!busy}><Sparkles size={14} /> Suggest</button><button className="pp-ghost" onClick={() => setMappings([...mappings, emptyMapping()])}><Plus size={14} /> Add</button></div></div>
            <div className="pp-map-table">
              <div className="pp-map-row pp-map-head"><span>Signal</span><span>Target</span><span>Type</span><span /></div>
              {mappings.map((m, idx) => <div key={idx} className="pp-map-row">
                <select value={m.signal} onChange={e => { const next = [...mappings]; next[idx] = { ...m, signal: e.target.value }; setMappings(next) }}>
                  <option value="">Select signal…</option>
                  {signals.map(s => <option key={String(s.name)} value={String(s.name)}>{String(s.name)}</option>)}
                  {m.signal && !signals.some(s => String(s.name) === m.signal) && <option value={m.signal}>{m.signal}</option>}
                </select>
                <input value={m.target} placeholder="left_motor / distance_sensor" onChange={e => { const next = [...mappings]; next[idx] = { ...m, target: e.target.value }; setMappings(next) }} />
                <select value={m.target_type} onChange={e => { const next = [...mappings]; next[idx] = { ...m, target_type: e.target.value as any }; setMappings(next) }}>
                  {['actuator','sensor','body','controller','custom'].map(t => <option key={t} value={t}>{t}</option>)}
                </select>
                <button className="pp-ghost pp-danger" onClick={() => setMappings(mappings.filter((_, i) => i !== idx))}><Trash2 size={13} /></button>
              </div>)}
              {mappings.length === 0 && <p className="pp-muted">No mappings yet. Click Suggest or add mappings manually.</p>}
            </div>
          </div>

          <div className="pp-subgrid">
            <div className="pp-block">
              <div className="pp-block-head"><h4><Settings2 size={14} /> Physics adapter</h4><span>mock or external bridge</span></div>
              <div className="pp-adapter-presets">
                {Object.keys(adapterPresets).map(key => <button key={key} className={`pp-chip ${adapterType === key ? 'active' : ''}`} onClick={() => { setAdapterType(key); const preset = (adapterPresets as any)[key]; setAdapterJson(JSON.stringify(preset, null, 2)); setAdapterEndpoint(String(preset.config?.endpoint || '')) }}>{key}</button>)}
              </div>
              <label className="pp-field"><span>Adapter endpoint (for external adapters)</span><input value={adapterEndpoint} placeholder="http://127.0.0.1:8765/mcp or bridge URL" onChange={e => setAdapterEndpoint(e.target.value)} /></label>
              <p className="pp-muted">Mock runs locally. External adapters return a <code>pending_bridge</code> contract; your physics runtime/OpenCode bridge can execute it and call <code>complete_prototype_run</code>.</p>
              <button className="pp-ghost" onClick={() => setShowAdvanced(v => !v)}>{showAdvanced ? 'Hide' : 'Show'} advanced JSON</button>
              {showAdvanced && <textarea className="pp-editor" value={adapterJson} onChange={e => setAdapterJson(e.target.value)} spellCheck={false} />}
            </div>
            <div className="pp-block">
              <div className="pp-block-head"><h4><Box size={14} /> Scene/config</h4><span>world & control</span></div>
              <textarea className="pp-editor" value={sceneDraft} onChange={e => setSceneDraft(e.target.value)} spellCheck={false} />
              <p className="pp-muted">Include environment, spawn pose, terrain, and control metadata (WiFi/Android app/Velxio bridge) as needed.</p>
            </div>
          </div>

          <div className="pp-block">
            <div className="pp-block-head"><h4><Play size={14} /> Run scenario</h4><div className="pp-actions">{Object.keys(scenarioPresets).map(k => <button key={k} className="pp-chip" onClick={() => setScenarioDraft(JSON.stringify(scenarioPresets[k], null, 2))}>{k}</button>)}</div></div>
            <textarea className="pp-editor pp-editor-small" value={scenarioDraft} onChange={e => setScenarioDraft(e.target.value)} spellCheck={false} />
            <div className="pp-actions"><button className="pp-primary" disabled={!!busy} onClick={() => void run()}><Zap size={14} />{busy === 'Running prototype' ? 'Running…' : 'Run prototype test'}</button></div>
          </div>

          <div className="pp-block">
            <div className="pp-block-head"><h4><CheckCircle2 size={14} /> Run history</h4><span>{runs.length} runs</span></div>
            <div className="pp-runs">
              {runs.length === 0 && <p className="pp-muted">No runs yet. Run a scenario to validate mappings and adapter behavior.</p>}
              {runs.map(r => <details key={r.id} className="pp-run">
                <summary>
                  <span className={`pp-status pp-status-${r.status}`}>{r.status}</span>
                  <span>{new Date(r.created_at || Date.now()).toLocaleString()}</span>
                  <code>{r.id.slice(0, 8)}</code>
                </summary>
                {r.status === 'pending_bridge' && <div className="pp-actions" style={{marginTop:8}}>
                  <button className="pp-ghost" onClick={async (e) => { e.preventDefault(); await navigator.clipboard.writeText(JSON.stringify((r.observations as any)?.bridge_contract ?? r.observations, null, 2)); onNotice?.('Bridge contract copied.') }}><Copy size={13} /> Copy bridge contract</button>
                </div>}
                <pre>{JSON.stringify({ scenario: r.scenario, inputs: r.inputs, observations: r.observations, assertions: r.assertions, logs: r.logs }, null, 2)}</pre>
              </details>)}
            </div>
          </div>
        </>}
      </section>
    </div>}
  </div>
}