'use strict'

const api = window.wireupInstaller

const state = {
  probe: null,
  options: null,
  installing: false,
  doneSteps: new Set(),
  totalSteps: 9,
}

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

function getOptions() {
  return {
    installDir: el('install-dir').value.trim(),
    projectsDir: el('projects-dir').value.trim(),
    dataDir: el('data-dir').value.trim(),
    backendPort: 8000,
    installSystemDeps: !isWindows() && el('install-system-deps').checked,
    missingSystemPackages: isWindows() ? [] : (state.probe?.apt?.missing || []),
  }
}

function addLog(line, level = 'out') {
  const log = el('log')
  const row = document.createElement('div')
  row.className = `log-line ${level}`
  row.textContent = line
  log.appendChild(row)
  log.scrollTop = log.scrollHeight
}

function updateProgress() {
  const done = Math.min(state.doneSteps.size, state.totalSteps)
  const percent = Math.round((done / state.totalSteps) * 100)
  setText('progress-percent', `${percent}%`)
  el('progress-fill').style.width = `${percent}%`
  setText('progress-label', done === state.totalSteps ? 'Finishing' : 'Working')
}

function showCompleteProgress() {
  setText('progress-percent', '100%')
  el('progress-fill').style.width = '100%'
  setText('progress-label', 'Finished')
  setText('progress-detail', 'Installation finished.')
}

function renderDone(result) {
  const host = el('done-paths')
  host.replaceChildren()
  const rows = [
    ['Application', result.installDir],
    ['Projects', result.projectsDir],
    ['User data', result.dataDir],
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

  if (type === 'step') {
    const { name, status, message: detail } = payload
    if (status === 'running') setText('progress-detail', name)
    if (status === 'done' || status === 'error') state.doneSteps.add(name)
    if (status === 'done') addLog(`Done: ${name}`, 'out')
    if (status === 'error') {
      setText('status', 'Failed')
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
  el('progress').hidden = true
  el('done').hidden = false
  el('install-button').hidden = true
  el('launch-button').hidden = false
  el('open-projects').hidden = false
  el('open-admin').hidden = false
  const systemDeps = el('install-system-deps')
  if (systemDeps) systemDeps.disabled = true
  document.querySelectorAll('[data-browse]').forEach(button => { button.disabled = true })
  setText('status', 'Done')
  setText('message', '')
}

async function startInstall() {
  if (state.installing) return
  const options = getOptions()
  if (!options.installDir || !options.projectsDir || !options.dataDir) {
    setText('message', 'Choose all three folders before installing.')
    return
  }

  const extraSteps = !isWindows() && options.installSystemDeps && options.missingSystemPackages.length ? 1 : 0
  state.totalSteps = (isWindows() ? 8 : 9) + extraSteps
  state.options = options
  state.installing = true
  state.doneSteps.clear()
  el('log').replaceChildren()
  el('progress').hidden = false
  el('done').hidden = true
  el('install-button').disabled = true
  el('install-button').textContent = 'Installing…'
  el('progress-fill').style.width = '0%'
  setText('progress-percent', '0%')
  setText('progress-label', 'Preparing')
  setText('progress-detail', 'Starting the installer…')
  setText('status', 'Working')
  setText('message', '')

  const result = await api.install(options)
  state.installing = false

  if (!result.ok) {
    el('install-button').disabled = false
    el('install-button').textContent = 'Retry install'
    setText('status', 'Failed')
    setText('progress-detail', result.error || 'Installation failed.')
    setText('message', result.error || 'Installation failed.')
    addLog(`Installation failed: ${result.error || 'unknown error'}`, 'err')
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

  const probe = await api.probe()
  state.probe = probe
  const windows = isWindows()

  setText('platform-tag', windows ? 'Windows · local install' : 'Linux Mint · local install')
  setText('system-line', `${probe.user} · ${probe.distro} · ${probe.arch} · ${probe.python}`)
  setText('done-copy', windows
    ? 'Launch it here or from the Start menu.'
    : 'Launch it here or from the applications menu.')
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

  el('install-button').addEventListener('click', startInstall)
  el('launch-button').addEventListener('click', () => {
    if (state.options) api.launch(state.options)
  })
  el('open-projects').addEventListener('click', () => {
    if (state.options) api.openPath(state.options.projectsDir)
  })
  el('open-admin').addEventListener('click', () => {
    if (state.options) api.openPath(`${state.options.dataDir}${separator()}wireup-admin-password.txt`)
  })
}

init().catch(error => {
  setText('status', 'Error')
  setText('message', `Installer error: ${error.message}`)
  addLog(`Installer error: ${error.message}`, 'err')
})
