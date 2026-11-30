'use strict'

const api = window.wireupInstaller

const state = {
  probe: null,
  options: null,
  installing: false,
  doneSteps: new Set(),
  totalSteps: 0,
  plan: [],
  stepStatus: {},
  step: 'folders',
  completed: [],
}

const STEPS = [
  { key: 'folders', label: 'Destination' },
  { key: 'config', label: 'Configuration' },
  { key: 'install', label: 'Installing' },
  { key: 'done', label: 'Done' },
]

const el = id => document.getElementById(id)

function isWindows() {
  return state.probe?.platform === 'win32'
}

function separator() {
  return isWindows() ? '\\' : '/'
}

function setText(id, value) {
  const node = el(id)
  if (node) node.textContent = value == null ? '' : String(value)
}

// Status pill carries the feedback kind via data-tone, never color alone.
function setStatus(text) {
  const node = el('status')
  if (!node) return
  node.textContent = text == null ? '' : String(text)
  const value = String(text || '')
  if (value === 'Working') node.dataset.tone = 'working'
  else if (value === 'Failed' || value === 'Error') node.dataset.tone = 'failed'
  else delete node.dataset.tone
}

// --- Wizard navigation --------------------------------------------------

function renderStepper() {
  const host = el('stepper')
  if (!host) return
  host.replaceChildren(...STEPS.map((step, i) => {
    const idx = i + 1
    const li = document.createElement('li')
    const active = state.step === step.key
    const reached = state.completed.includes(step.key) || active
    li.className = `stepper-item${active ? ' active' : ''}${state.completed.includes(step.key) ? ' done' : ''}`
    li.innerHTML = `<span class="stepper-dot">${state.completed.includes(step.key) ? '✓' : idx}</span><span class="stepper-label">${step.label}</span>`
    return li
  }))
}

function showStep(key) {
  state.step = key
  for (const step of STEPS) {
    const section = document.querySelector(`.step[data-step="${step.key}"]`)
    if (section) section.hidden = step.key !== key
  }
  renderStepper()
  updateFooter()
  // Scroll the card body into view for the new step.
  const card = document.querySelector('.card-body')
  if (card && card.scrollIntoView) card.scrollIntoView({ block: 'start', behavior: 'smooth' })
}

function updateFooter() {
  const foot = el('foot')
  const back = el('back-button')
  const next = el('next-button')
  if (state.step === 'install' || state.step === 'done') {
    if (foot) foot.hidden = true
    return
  }
  if (foot) foot.hidden = false
  if (state.step === 'folders') {
    if (back) back.hidden = true
    if (next) { next.hidden = false; next.textContent = 'Next' }
  } else if (state.step === 'config') {
    if (back) { back.hidden = false; back.textContent = 'Back' }
    if (next) { next.hidden = false; next.textContent = 'Install WireUp' }
  }
}

function nextStep() {
  if (state.step === 'folders') {
    if (!validateFolders()) return
    state.completed.push('folders')
    showStep('config')
    return
  }
  if (state.step === 'config') {
    if (!validateConfig()) return
    state.completed.push('config')
    startInstall()
  }
}

function backStep() {
  if (state.step === 'config') {
    showStep('folders')
  }
}

function validateFolders() {
  const options = getOptions()
  if (!options.installDir || !options.projectsDir || !options.dataDir) {
    setText('message', 'Choose all three folders before continuing.')
    return false
  }
  setText('message', '')
  return true
}

function validateConfig() {
  const options = getOptions()
  if (!options.jwtSecret || options.jwtSecret.length < 32) {
    setText('message', 'JWT secret must be at least 32 characters. Use Regenerate, or type a longer key.')
    return false
  }
  if (!(options.backendPort >= 1024 && options.backendPort <= 65535)) {
    setText('message', 'Backend port must be between 1024 and 65535.')
    return false
  }
  setText('message', '')
  return true
}

// --- Install options ----------------------------------------------------

function getOptions() {
  const port = parseInt(el('backend-port').value, 10)
  return {
    installDir: el('install-dir').value.trim(),
    projectsDir: el('projects-dir').value.trim(),
    dataDir: el('data-dir').value.trim(),
    backendPort: Number.isInteger(port) && port >= 1024 && port <= 65535 ? port : 8000,
    jwtSecret: el('jwt-secret').value.trim(),
    installSystemDeps: !isWindows() && el('install-system-deps').checked,
    missingSystemPackages: isWindows() ? [] : (state.probe?.apt?.missing || []),
  }
}

// --- Progress / checklist ------------------------------------------------

function addLog(line, level = 'out') {
  const log = el('log')
  const row = document.createElement('div')
  row.className = `log-line ${level}`
  row.textContent = line
  log.appendChild(row)
  log.scrollTop = log.scrollHeight
}

function renderChecklist() {
  const host = el('step-list')
  if (!host) return
  const running = state.plan.find(name => state.stepStatus[name] === 'running')
  host.replaceChildren(...state.plan.map(name => {
    const status = state.stepStatus[name] || 'pending'
    const row = document.createElement('div')
    row.className = `step-row ${status}`
    const dot = document.createElement('span')
    dot.className = 'step-dot'
    dot.textContent = status === 'done' ? '✓' : status === 'error' ? '!' : status === 'running' ? '•' : status === 'skipped' ? '–' : ''
    const label = document.createElement('span')
    label.className = 'step-label'
    label.textContent = name
    row.append(dot, label)
    if (status === 'running') label.classList.add('current')
    return row
  }))
  if (running) host.scrollTop = host.scrollHeight
}

function updateProgress() {
  const complete = state.plan.filter(name => {
    const s = state.stepStatus[name]
    return s === 'done' || s === 'skipped'
  }).length
  const total = state.totalSteps || state.plan.length
  const percent = total ? Math.round((complete / total) * 100) : 0
  const running = state.plan.find(name => state.stepStatus[name] === 'running')
  setText('progress-percent', `${percent}%`)
  el('progress-fill').style.width = `${percent}%`
  setText('progress-label', complete >= total ? 'Finishing' : 'Working')
  setText('progress-detail', running || `${complete} of ${total} steps done`)
  renderChecklist()
}

function showCompleteProgress() {
  setText('progress-percent', '100%')
  el('progress-fill').style.width = '100%'
  setText('progress-label', 'Finished')
  setText('progress-detail', 'Installation finished.')
  renderChecklist()
}

function renderDone(result) {
  const host = el('done-paths')
  host.replaceChildren()
  const rows = [
    ['Application', result.installDir],
    ['Projects', result.projectsDir],
    ['User data', result.dataDir],
    ['Backend port', String(result.backendPort || 8000)],
    ['JWT secret', result.jwtSecret ? `${result.jwtSecret.slice(0, 8)}… (${result.jwtSecret.length} chars)` : 'auto-generated'],
  ]
  for (const [label, value] of rows) {
    const row = document.createElement('div')
    const key = document.createElement('span')
    const code = document.createElement('code')
    key.textContent = label
    code.textContent = value
    row.append(key, code)
    host.appendChild(row)
  }
}

function handleEvent(message) {
  const type = message?.event
  const payload = message.payload || {}

  if (type === 'log') {
    addLog(payload.line || '', payload.level || 'out')
    return
  }

  if (type === 'plan') {
    state.plan = Array.isArray(payload.steps) ? payload.steps : []
    state.totalSteps = state.plan.length
    state.stepStatus = {}
    renderChecklist()
    updateProgress()
    return
  }

  if (type === 'step') {
    const { name, status, message: detail } = payload
    state.stepStatus[name] = status
    if (status === 'running') {
      setText('progress-detail', name)
    } else if (status === 'done') {
      setText('progress-detail', `${name} — done`)
      addLog(`Done: ${name}`, 'out')
    } else if (status === 'skipped') {
      setText('progress-detail', `${name} — already installed`)
      addLog(`Skipped: ${name} (already installed)`, 'out')
    } else if (status === 'error') {
      setStatus('Failed')
      setText('progress-detail', detail || name)
      addLog(`Failed: ${name}${detail ? ` — ${detail}` : ''}`, 'err')
    }
    updateProgress()
    return
  }

  if (type === 'complete') {
    state.installing = false
    showCompleteProgress()
    addLog('Installation complete.', 'out')
    state.options = getOptions()
    renderDone(payload)
    finish()
  }
}

function finish() {
  state.completed.push('install')
  showStep('done')
  setStatus('Done')
  setText('message', '')
  const systemDeps = el('install-system-deps')
  if (systemDeps) systemDeps.disabled = true
  document.querySelectorAll('[data-browse]').forEach(button => { button.disabled = true })
}

async function startInstall() {
  if (state.installing) return
  const options = getOptions()
  state.options = options
  state.installing = true
  state.doneSteps.clear()
  state.plan = []
  state.totalSteps = 0
  state.stepStatus = {}
  el('log').replaceChildren()
  setStatus('Working')
  setText('message', '')
  el('progress-fill').style.width = '0%'
  setText('progress-percent', '0%')
  setText('progress-label', 'Preparing')
  setText('progress-detail', 'Starting the installer…')
  showStep('install')

  const result = await api.install(options)
  state.installing = false

  if (!result.ok) {
    setStatus('Failed')
    setText('progress-detail', result.error || 'Installation failed.')
    setText('message', result.error || 'Installation failed.')
    addLog(`Installation failed: ${result.error || 'unknown error'}`, 'err')
    // Return to configuration so the user can fix and retry.
    showStep('config')
    return
  }

  state.options = options
  renderDone(result)
  finish()
}

function renderInstallList() {
  const host = el('install-list')
  const items = isWindows()
    ? [
      'WireUp desktop app',
      'Python backend and local MCP server',
      'Bundled Python runtime (nothing to install separately)',
      'Arduino CLI, cores and libraries',
      'OpenCode CLI',
      'Windows launcher and Start menu shortcut',
    ]
    : [
      'WireUp desktop app',
      'Python backend and local MCP server',
      'Private Python environment',
      'Arduino CLI, cores and libraries',
      'OpenCode CLI',
      'Desktop launcher and menu entry',
    ]
  host.replaceChildren(...items.map(text => {
    const item = document.createElement('li')
    item.textContent = text
    return item
  }))
}

async function init() {
  api.onEvent(handleEvent)

  const defaults = await api.defaults()
  el('install-dir').value = defaults.installDir
  el('projects-dir').value = defaults.projectsDir
  el('data-dir').value = defaults.dataDir
  el('backend-port').value = defaults.backendPort
  el('jwt-secret').value = defaults.jwtSecret

  const probe = await api.probe()
  state.probe = probe
  const windows = isWindows()

  setText('system-line', `${probe.user} · ${probe.distro} · ${probe.arch} · ${probe.python}`)
  setText('done-copy', windows
    ? 'Launch it here or from the Start menu, then sign in with your admin credentials.'
    : 'Launch it here or from the applications menu, then sign in with your admin credentials.')
  renderInstallList()

  if (windows) {
    el('system-packages').hidden = true
  } else {
    el('system-packages').hidden = false
    const missing = probe.apt?.missing || []
    const checkbox = el('install-system-deps')
    checkbox.disabled = missing.length === 0
    checkbox.checked = missing.length > 0
    setText(
      'package-status',
      missing.length
        ? `${missing.length} package group(s) will be installed: ${missing.join(', ')}`
        : 'All required system packages are installed.',
    )
  }

  document.querySelectorAll('[data-browse]').forEach(button => {
    button.addEventListener('click', async () => {
      const input = el(button.dataset.browse)
      const chosen = await api.chooseDirectory({
        title: `Choose ${input.closest('.field')?.querySelector('span')?.textContent || 'folder'}`,
        defaultPath: input.value,
      })
      if (chosen) input.value = chosen
    })
  })

  el('next-button').addEventListener('click', nextStep)
  el('back-button').addEventListener('click', backStep)

  el('regen-secret').addEventListener('click', async () => {
    el('jwt-secret').value = await api.defaults().then(d => d.jwtSecret)
  })

  el('launch-button').addEventListener('click', () => {
    if (state.options) api.launch(state.options)
  })
  el('open-projects').addEventListener('click', () => {
    if (state.options) api.openPath(state.options.projectsDir)
  })
  el('open-admin').addEventListener('click', () => {
    if (state.options) api.openPath(`${state.options.dataDir}${separator()}wireup-admin-password.txt`)
  })

  showStep('folders')
}

init().catch(error => {
  setStatus('Error')
  setText('message', `Installer error: ${error.message}`)
  addLog(`Installer error: ${error.message}`, 'err')
})
