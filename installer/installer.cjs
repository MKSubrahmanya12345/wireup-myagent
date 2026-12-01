'use strict'

/**
 * WireUp installer engine.
 *
 * Runs inside the installer Electron app. It copies the staged payload into the
 * user-selected install directory, writes user-specific configuration, creates
 * a launcher/start-menu entry, and initializes the local database/login keys.
 */

const fs = require('fs')
const fsp = fs.promises
const path = require('path')
const os = require('os')
const crypto = require('crypto')
const { spawn, execFile } = require('child_process')
const { promisify } = require('util')

const execFileAsync = promisify(execFile)

const APP_NAME = 'WireUp'
const BACKEND_PORT = 8000
const IS_WINDOWS = process.platform === 'win32'

const APT_GROUPS = [
  ['python3'], ['python3-venv'], ['python3-pip'], ['curl'], ['ca-certificates'],
  ['tar'], ['unzip'], ['xz-utils'], ['libgtk-3-0'], ['libnss3'],
  ['libasound2', 'libasound2t64'], ['libgbm1'], ['libxss1'], ['libxtst6'],
  ['libx11-xcb1'], ['libxcomposite1'], ['libxdamage1'], ['libxrandr2'],
  ['libatk1.0-0'], ['libatk-bridge2.0-0'], ['libatspi2.0-0'],
  ['libcups2', 'libcups2t64'], ['libdrm2'], ['libxkbcommon0'],
  ['libpango-1.0-0'], ['libcairo2'], ['libnotify4'], ['libsecret-1-0'],
  ['libglib2.0-0'], ['libxshmfence1'], ['libxext6'], ['libxfixes3'],
  ['libxi6'], ['libdbus-1-3'], ['libusb-1.0-0'], ['fonts-liberation'],
  ['iproute2'], ['slirp4netns'],
]

const OPTIONAL_APT_GROUPS = [['qemu-system-xtensa'], ['libslirp0'], ['libpixman-1-0']]

const ARDUINO_URLS = [
  'https://github.com/earlephilhower/arduino-pico/releases/download/global/package_rp2040_index.json',
  'https://espressif.github.io/arduino-esp32/package_esp32_index.json',
]
const ARDUINO_CORES = ['arduino:avr', 'rp2040:rp2040', 'esp32:esp32']
const ARDUINO_LIBRARIES = [
  'Adafruit BusIO', 'Adafruit GFX Library', 'Adafruit SSD1306', 'ArduinoJson',
]

function emit(send, type, payload = {}) {
  if (typeof send === 'function') send(type, payload)
}

function defaults() {
  const home = os.homedir()
  // Pre-generate the JWT secret so the installer UI can show and let the user
  // review/edit it before install — instead of leaving a blank .env value.
  const jwtSecret = crypto.randomBytes(32).toString('hex')
  if (IS_WINDOWS) {
    const local = process.env.LOCALAPPDATA || path.join(home, 'AppData', 'Local')
    const roaming = process.env.APPDATA || path.join(home, 'AppData', 'Roaming')
    return {
      installDir: path.join(local, 'Programs', 'WireUp'),
      projectsDir: path.join(home, 'wireup-projects'),
      dataDir: path.join(roaming, 'WireUp'),
      backendPort: BACKEND_PORT,
      jwtSecret,
    }
  }
  return {
    installDir: path.join(home, '.local', 'opt', 'wireup'),
    projectsDir: path.join(home, 'wireup-projects'),
    dataDir: path.join(home, '.local', 'share', 'wireup'),
    backendPort: BACKEND_PORT,
    jwtSecret,
  }
}

function shellQuote(value) {
  return `'${String(value).replace(/'/g, `'\\''`)}'`
}

// freedesktop.org desktop entries quote Exec arguments with double quotes,
// not shell single quotes. See Desktop Entry Specification §7.
function desktopQuote(value) {
  const raw = String(value)
  if (!/[\s"'`\\$<>~|&;#*?()]/.test(raw)) return raw
  const escaped = raw
    .replace(/\\/g, '\\\\\\\\')
    .replace(/"/g, '\\\\"')
    .replace(/`/g, '\\\\`')
    .replace(/\$/g, '\\\\$')
  return `"${escaped}"`
}

function psQuote(value) {
  return `'${String(value).replace(/'/g, "''")}'`
}

function exists(target) {
  try {
    fs.accessSync(target, fs.constants.F_OK)
    return true
  } catch {
    return false
  }
}

function firstExisting(candidates) {
  return candidates.find(candidate => candidate && exists(candidate)) || null
}

// SHA-256 over the contents of a directory (files only, sorted, names
// included). Used to detect whether the installed app/backend code still
// matches the payload, so re-running the installer over an older version
// actually refreshes the code instead of skipping it.
async function dirContentHash(dir, skip = []) {
  const crypto = require('crypto')
  const hash = crypto.createHash('sha256')
  const files = []
  async function walk(d) {
    let entries
    try { entries = await fsp.readdir(d, { withFileTypes: true }) } catch { return }
    for (const e of entries) {
      if (skip.includes(e.name)) continue
      const full = path.join(d, e.name)
      if (e.isDirectory()) await walk(full)
      else if (e.isFile()) files.push(full)
    }
  }
  await walk(dir)
  files.sort()
  for (const f of files) {
    hash.update(path.relative(dir, f))
    hash.update('\0')
    hash.update(await fsp.readFile(f))
    hash.update('\0')
  }
  return hash.digest('hex')
}

// Does the installed app still match the payload app? Hashes the code-bearing
// parts only (app.asar holds electron/main.cjs; resources/app/frontend holds
// the built SPA), skipping the large Electron runtime binaries so this is fast.
async function appCodeMatches(installedApp, payloadApp) {
  if (!exists(payloadApp) || !exists(installedApp)) return false
  const binary = IS_WINDOWS ? 'wireup-mcp.exe' : 'wireup-mcp'
  // A half-installed app can still contain app.asar/frontend while the
  // executable is gone; that must never be treated as "already installed".
  if (!exists(path.join(payloadApp, binary)) || !exists(path.join(installedApp, binary))) return false
  const crypto = require('crypto')
  const hash = crypto.createHash('sha256')
  const asar = path.join(payloadApp, 'app.asar')
  if (exists(asar)) hash.update('asar\0' + await fsp.readFile(asar) + '\0')
  const frontend = path.join(payloadApp, 'resources', 'app', 'frontend')
  if (exists(frontend)) hash.update('fe\0' + await dirContentHash(frontend) + '\0')
  const payload = hash.digest('hex')

  const hash2 = crypto.createHash('sha256')
  const asar2 = path.join(installedApp, 'app.asar')
  if (exists(asar2)) hash2.update('asar\0' + await fsp.readFile(asar2) + '\0')
  const frontend2 = path.join(installedApp, 'resources', 'app', 'frontend')
  if (exists(frontend2)) hash2.update('fe\0' + await dirContentHash(frontend2) + '\0')
  const installed = hash2.digest('hex')
  return payload === installed
}

// Does the installed backend source still match the payload backend source?
async function backendCodeMatches(installedBackend, payloadBackend) {
  if (!exists(payloadBackend) || !exists(installedBackend)) return false
  return dirContentHash(payloadBackend) === dirContentHash(installedBackend)
}

function tarRoot() {
  return path.resolve(__dirname, '..')
}

function sourceLayout() {
  const root = tarRoot()
  const resources = path.dirname(root)
  const payload = firstExisting([
    path.join(root, 'payload'),
    path.join(resources, 'payload'),
  ])
  const base = payload || root
  const app = firstExisting([
    path.join(base, 'app'),
    path.join(root, 'release', 'linux-unpacked'),
    path.join(root, 'release', 'win-unpacked'),
  ])
  const python = firstExisting([
    path.join(base, 'python'),
    // Tarball: the staged payload above wins. `npm run installer` from a
    // checkout: root is the repo root, which contains backend/ directly.
    // The parent directory (or a legacy sibling `wireup/`) does not.
    root,
  ])
  const wheels = firstExisting([
    path.join(base, 'wheels'),
    path.join(root, 'wheels'),
  ])
  const bin = firstExisting([path.join(base, 'bin'), path.join(root, 'bin')])
  const arduino = firstExisting([
    path.join(base, 'resources', 'arduino15'),
    path.join(os.homedir(), '.arduino15'),
  ])
  const qemu = firstExisting([
    process.env.WIREUP_QEMU_XTENSA || '',
    path.join(base, 'qemu', 'qemu-system-xtensa'),
  ])
  const pythonEnv = firstExisting([
    path.join(base, 'python-env'),
    path.join(base, 'python', '.venv'),
  ])
  const pythonRuntime = firstExisting([
    path.join(base, 'python-runtime', 'python.exe'),
    path.join(base, 'python-runtime', 'bin', 'python'),
  ])
  const getPip = path.join(base, 'python-runtime', 'get-pip.py')
  return { root, resources, payload, base, app, python, pythonEnv, wheels, bin, arduino, qemu, pythonRuntime, getPip }
}

async function runAsync(command, args, options = {}) {
  const { stdout } = await execFileAsync(command, args, {
    timeout: options.timeout || 15000,
    env: { ...process.env, ...(options.env || {}) },
    cwd: options.cwd,
  })
  return String(stdout || '').trim()
}

function splitLines(chunk, onLine) {
  const parts = String(chunk).split(/\r?\n/)
  for (const line of parts) if (line) onLine(line)
}

function runCommand(command, args, options, send, label) {
  return new Promise((resolve, reject) => {
    const display = `${command} ${args.map(shellQuote).join(' ')}`
    emit(send, 'log', { level: 'cmd', line: `$ ${display}`, step: label })
    const child = spawn(command, args, {
      cwd: options.cwd,
      env: { ...process.env, ...(options.env || {}) },
      stdio: ['ignore', 'pipe', 'pipe'],
    })
    const forward = (stream, level) => {
      stream.setEncoding('utf8')
      stream.on('data', chunk => splitLines(chunk, line => {
        emit(send, 'log', { level, line: line.slice(0, 1200), step: label })
      }))
    }
    forward(child.stdout, 'out')
    forward(child.stderr, 'err')
    child.on('error', error => reject(new Error(`${label}: ${error.message}`)))
    child.on('close', code => {
      if (code === 0) resolve()
      else reject(new Error(`${label} exited with status ${code}`))
    })
  })
}

async function step(send, name, fn) {
  emit(send, 'step', { name, status: 'running' })
  try {
    const result = await fn()
    emit(send, 'step', { name, status: 'done' })
    return result
  } catch (error) {
    emit(send, 'step', { name, status: 'error', message: error.message })
    throw error
  }
}

// ── Component purger ──────────────────────────────────────────────────────────
// Each installable component records its own state in a manifest. On reinstall:
//   - if it is already done (and the artifact still exists) → skip it
//   - if it errored or is half-done → purge only that component's files and
//     reinstall it, instead of wiping the whole install (saves time).
const STATE_FILE = '.wireup-install-state.json'
const VERSION_FILE_NAME = 'wireup-version.json'

async function loadState(installDir) {
  try {
    const raw = await fsp.readFile(path.join(installDir, STATE_FILE), 'utf8')
    const parsed = JSON.parse(raw)
    return parsed && typeof parsed === 'object' ? parsed : {}
  } catch {
    return {}
  }
}

async function saveState(installDir, state) {
  try {
    await fsp.writeFile(path.join(installDir, STATE_FILE), JSON.stringify(state, null, 2), { mode: 0o600 })
  } catch {
    // Persisting state is best-effort; a failure here must not break the install.
  }
}

// Component steps now run concurrently, so read-modify-write of the manifest
// must be serialized or two workers would clobber each other's status.
let stateWriteChain = Promise.resolve()
async function updateComponentState(installDir, key, value) {
  const operation = stateWriteChain.then(async () => {
    const state = await loadState(installDir)
    state[key] = value
    await saveState(installDir, state)
  })
  stateWriteChain = operation.catch(() => {})
  return operation
}

async function parallelSteps(tasks) {
  const results = await Promise.allSettled(tasks.map(task => task()))
  const failure = results.find(result => result.status === 'rejected')
  if (failure) throw failure.reason
}

async function mapWithConcurrency(items, limit, worker) {
  let cursor = 0
  let firstError = null
  const count = Math.max(1, Math.min(limit, items.length))
  await Promise.all(Array.from({ length: count }, async () => {
    while (true) {
      const index = cursor++
      if (index >= items.length) return
      try {
        await worker(items[index], index)
      } catch (error) {
        if (!firstError) firstError = error
      }
    }
  }))
  if (firstError) throw firstError
}

async function purgePaths(targets, send, label) {
  if (typeof targets === 'function') {
    await targets(send, label)
    return
  }
  for (const target of targets) {
    if (!target) continue
    try {
      await fsp.rm(target, { recursive: true, force: true })
      emit(send, 'log', { level: 'out', line: `Purged ${path.basename(target) || target}`, step: label })
    } catch (error) {
      emit(send, 'log', { level: 'warn', line: `Could not purge ${target}: ${error.message}`, step: label })
    }
  }
}

// Wrapper around `step` that adds skip / purge-then-reinstall semantics.
// opts: { purge: [paths], done: async () => boolean }
async function componentStep(send, installDir, name, key, opts, fn) {
  const state = await loadState(installDir)
  const entry = state[key]
  const isDone = entry?.status === 'done'
  let purgeNeeded = false

  if (isDone) {
    emit(send, 'log', { level: 'out', line: `${name} marked done — skipping.`, step: name })
    emit(send, 'step', { name, status: 'skipped' })
    return
  } else if (entry?.status === 'error') {
    emit(send, 'log', { level: 'warn', line: `${name} previously failed — purging its files and retrying.`, step: name })
    purgeNeeded = true
  } else if (entry?.status === 'running') {
    // A previous run was interrupted mid-install; clear its partial output.
    emit(send, 'log', { level: 'warn', line: `${name} was interrupted — purging partial files and retrying.`, step: name })
    purgeNeeded = true
  }

  if (purgeNeeded && opts.purge?.length) {
    await purgePaths(opts.purge, send, name)
  }

  emit(send, 'step', { name, status: 'running' })
  await updateComponentState(installDir, key, { status: 'running', at: new Date().toISOString() })
  try {
    const result = await fn()
    await updateComponentState(installDir, key, { status: 'done', at: new Date().toISOString() })
    emit(send, 'step', { name, status: 'done' })
    return result
  } catch (error) {
    await updateComponentState(installDir, key, { status: 'error', at: new Date().toISOString(), message: error.message })
    emit(send, 'step', { name, status: 'error', message: error.message })
    throw error
  }
}

async function ensureDir(target) {
  await fsp.mkdir(target, { recursive: true })
  const probe = path.join(target, `.wireup-write-${process.pid}`)
  await fsp.writeFile(probe, 'ok')
  await fsp.unlink(probe)
}

async function copyTree(source, destination, ignore = []) {
  if (!source) throw new Error(`Missing staged source: ${source}`)
  await fsp.mkdir(destination, { recursive: true })

  if (ignore.length) {
    // Filter BEFORE copying: a checkout's .git objects are read-only, so
    // copying first and deleting afterwards fails on a normal user install.
    const blocked = new Set(ignore)
    await fsp.cp(source, destination, {
      recursive: true,
      force: true,
      filter: (entry) => {
        const rel = path.relative(source, entry)
        return !rel.split(path.sep).some(part => blocked.has(part))
      },
    })
  } else if (IS_WINDOWS) {
    // robocopy returns 1 when it copies files, which is a success.
    try {
      await execFileAsync('robocopy', [
        source, destination, '/E', '/NFL', '/NDL', '/NJH', '/NJS', '/NP', '/R:1', '/W:1',
      ], { timeout: 300000 })
    } catch (error) {
      if (error.code !== 1) throw error
    }
  } else {
    // Electron patches fs so paths under *.asar become a virtual filesystem.
    // fs.cp() therefore chokes on resources/app.asar ("Invalid package"). Use
    // the OS copy tool so the archive is copied as a plain file.
    await execFileAsync('cp', ['-a', `${source}${path.sep}.`, destination], { timeout: 300000 })
  }

  for (const name of ignore) {
    if (name === '__pycache__') {
      if (IS_WINDOWS) {
        await execFileAsync('powershell.exe', [
          '-NoProfile', '-Command',
          `Get-ChildItem -Path ${psQuote(destination)} -Recurse -Directory -Filter '__pycache__' -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force`,
        ], { timeout: 120000 }).catch(() => {})
      } else {
        await execFileAsync('find', [
          destination, '-type', 'd', '-name', '__pycache__', '-prune', '-exec', 'rm', '-rf', '{}', '+',
        ], { timeout: 120000 }).catch(() => {})
      }
    } else {
      await fsp.rm(path.join(destination, name), { recursive: true, force: true })
    }
  }
}

// A venv built on the release runner points at that runner's Python via
// symlinks, shebangs, and pyvenv.cfg. After copying it into the user's install
// dir, rebind all three to the local interpreter so no build-machine path is
// needed at runtime.
async function localPythonExecutable() {
  if (process.env.WIREUP_PYTHON && exists(process.env.WIREUP_PYTHON)) {
    return path.resolve(process.env.WIREUP_PYTHON)
  }
  for (const command of ['python3', 'python']) {
    try {
      const value = await runAsync(command, ['-c', 'import sys; print(sys.executable)'], { timeout: 10000 })
      if (value && exists(value)) return value
    } catch {
      // Try the next interpreter name.
    }
  }
  return IS_WINDOWS ? null : '/usr/bin/python3'
}

async function relocateVenv(venvDir, sourceDir) {
  const bin = path.join(venvDir, 'bin')
  const venvPython = path.join(bin, 'python')
  const localPython = await localPythonExecutable()
  let entries = []
  try {
    entries = await fsp.readdir(bin, { withFileTypes: true })
  } catch {
    return
  }

  for (const entry of entries) {
    if (!entry.isFile() && !entry.isSymbolicLink()) continue
    const target = path.join(bin, entry.name)

    if (entry.isSymbolicLink()) {
      // Never write through a symlink — that would clobber the system Python.
      if (!/^python/.test(entry.name)) continue
      let link
      try { link = await fsp.readlink(target) } catch { continue }
      if (path.isAbsolute(link) && !link.startsWith(venvDir + path.sep) && localPython) {
        await fsp.unlink(target)
        await fsp.symlink(localPython, target)
      }
      continue
    }

    let content
    try {
      content = await fsp.readFile(target, 'utf8')
    } catch {
      continue
    }
    if (!content.startsWith('#!')) continue
    const firstLine = content.slice(0, content.indexOf('\n'))
    if (!sourceDir || !firstLine.includes(sourceDir)) {
      if (!/python/.test(firstLine)) continue
    }
    const newline = content.includes('\r\n') ? '\r\n' : '\n'
    const rest = content.slice(content.indexOf('\n') + 1)
    const mode = (await fsp.stat(target)).mode
    await fsp.writeFile(target, `#!${venvPython}${newline}${rest}`, { mode })
  }

  const cfg = path.join(venvDir, 'pyvenv.cfg')
  try {
    const original = await fsp.readFile(cfg, 'utf8')
    const home = localPython ? path.dirname(localPython) : path.dirname(process.execPath)
    const executable = localPython || venvPython
    const patched = original
      .replace(/^home\s*=.*$/m, `home = ${home}`)
      .replace(/^executable\s*=.*$/m, `executable = ${executable}`)
      .replace(/^command\s*=.*$/m, `command = ${executable} -m venv`)
    await fsp.writeFile(cfg, patched)
  } catch {
    // Older Python versions may omit pyvenv.cfg fields; not fatal.
  }
}

// A prebuilt venv is only useful if its compiled wheels match the interpreter
// on this machine. Probe the real imports both the backend and the local
// LangGraph agent need at startup, so an old venv missing the agent packages is
// upgraded instead of being reused.
async function venvUsable(venvDir) {
  const python = path.join(venvDir, 'bin', 'python')
  if (!exists(python)) return false
  try {
    const result = await runAsync(python, [
      '-c', 'import sys; import uvicorn, fastapi, aiosqlite, langgraph, langchain_aws, langchain_mcp_adapters, langchain_openai, mcp; print("%d.%d" % sys.version_info[:2])',
    ], { timeout: 30000 })
    return Boolean(result)
  } catch {
    return false
  }
}

async function installPythonEnvironment(installDir, layout, send, venvDir) {
  const stagedPython = layout.python || installDir
  const requirements = firstExisting([
    path.join(stagedPython, 'backend', 'requirements.txt'),
    path.join(installDir, 'python', 'backend', 'requirements.txt'),
  ])
  if (!requirements) throw new Error('Backend requirements.txt is missing from the payload.')
  const agentRequirements = firstExisting([
    path.join(stagedPython, 'langgraph-agent', 'requirements.txt'),
    path.join(installDir, 'python', 'langgraph-agent', 'requirements.txt'),
  ])
  // The local agent shares the backend interpreter, so both requirement files
  // are installed in the same pass.
  const requirementArgs = ['-r', requirements]
  if (agentRequirements) requirementArgs.push('-r', agentRequirements)
  const wheels = firstExisting([layout.wheels, path.join(installDir, 'wheels')])

  if (IS_WINDOWS) {
    if (!layout.pythonRuntime) throw new Error('Bundled Python runtime is missing.')
    await copyTree(path.dirname(layout.pythonRuntime), path.join(installDir, 'python-runtime'))
    const python = path.join(installDir, 'python-runtime', 'python.exe')
    const getPip = path.join(installDir, 'python-runtime', 'get-pip.py')
    await runCommand(python, [getPip, '--no-warn-script-location'], {}, send, 'Bootstrap pip')
    if (wheels) {
      try {
        await runCommand(python, [
          '-m', 'pip', 'install', '--no-index', '--find-links', wheels, ...requirementArgs,
        ], {}, send, 'Install Python packages from bundle')
        return
      } catch (offlineError) {
        emit(send, 'log', {
          level: 'warn',
          line: `${offlineError.message}; retrying from PyPI.`,
          step: 'Python packages',
        })
      }
    }
    await runCommand(python, ['-m', 'pip', 'install', ...requirementArgs], {}, send, 'Install Python packages online')
    return
  }

  if (layout.pythonEnv) {
    try {
      await copyTree(layout.pythonEnv, venvDir)
      await relocateVenv(venvDir, layout.pythonEnv)
      if (await venvUsable(venvDir)) {
        emit(send, 'log', {
          level: 'out',
          line: 'Using prebuilt Python environment — skipped venv creation and pip.',
          step: 'Creating Python environment',
        })
        return
      }
      emit(send, 'log', {
        level: 'warn',
        line: 'Prebuilt Python environment does not match this system; rebuilding it locally.',
        step: 'Creating Python environment',
      })
    } catch (error) {
      emit(send, 'log', {
        level: 'warn',
        line: `Could not use the prebuilt Python environment (${error.message}); rebuilding it locally.`,
        step: 'Creating Python environment',
      })
    }
    await fsp.rm(venvDir, { recursive: true, force: true }).catch(() => {})
  }

  await runCommand('python3', ['-m', 'venv', venvDir], {}, send, 'Create Python venv')
  const pip = path.join(venvDir, 'bin', 'pip')
  if (wheels) {
    try {
      await runCommand(pip, [
        'install', '--no-index', '--find-links', wheels, ...requirementArgs,
      ], {}, send, 'Install Python packages from bundle')
    } catch (offlineError) {
      emit(send, 'log', {
        level: 'warn',
        line: `${offlineError.message}; retrying from PyPI.`,
        step: 'Python packages',
      })
      await runCommand(pip, ['install', ...requirementArgs], {}, send, 'Install Python packages online')
    }
  } else {
    await runCommand(pip, ['install', ...requirementArgs], {}, send, 'Install Python packages online')
  }
  if (!exists(path.join(venvDir, 'bin', 'python'))) {
    throw new Error('Python venv was not created correctly.')
  }
}

async function isPackageInstalled(name) {
  try {
    const result = await runAsync('dpkg-query', ['-W', '-f=${Status}', name])
    return result.includes('install ok installed')
  } catch {
    return false
  }
}

async function majorRelease() {
  try {
    const raw = await runAsync('lsb_release', ['-rs'])
    return Number.parseInt(raw.split('.')[0], 10) || 0
  } catch {
    return 0
  }
}

async function aptStatus() {
  const major = await majorRelease()
  const groups = []
  for (const group of APT_GROUPS) {
    const status = []
    for (const name of group) status.push({ name, installed: await isPackageInstalled(name) })
    const installed = status.some(item => item.installed)
    const preferred = major >= 22
      ? (status.find(item => item.name.endsWith('t64')) || status[0])
      : status[0]
    groups.push({ name: preferred.name, names: group, installed, status })
  }
  const optional = []
  for (const group of OPTIONAL_APT_GROUPS) {
    const status = []
    for (const name of group) status.push({ name, installed: await isPackageInstalled(name) })
    optional.push({ name: group[0], names: group, installed: status.some(item => item.installed), status })
  }
  return { major, groups, optional, missing: groups.filter(group => !group.installed).map(group => group.name) }
}

async function toolVersion(command, args = ['--version']) {
  try {
    return await runAsync(command, args, { timeout: 8000 })
  } catch (error) {
    return `unavailable (${error.message})`
  }
}

async function probeSystem() {
  const layout = sourceLayout()
  let apt = { major: 0, groups: [], optional: [], missing: [] }
  let python
  let distro

  if (IS_WINDOWS) {
    python = layout.pythonRuntime ? 'bundled Python 3.12' : 'python.exe not found'
    distro = `Windows ${os.release()}`
  } else {
    apt = await aptStatus()
    python = await toolVersion('python3', ['--version'])
    distro = await runAsync('lsb_release', ['-ds']).catch(() => 'Linux Mint')
  }

  const tool = name => Boolean(firstExisting([
    path.join(layout.bin || '', name),
    path.join(layout.base || '', 'bin', name),
  ]))

  return {
    home: os.homedir(),
    user: os.userInfo().username,
    platform: process.platform,
    arch: process.arch,
    distro,
    python,
    apt,
    defaults: defaults(),
    bundled: {
      app: Boolean(layout.app),
      python: Boolean(layout.python),
      pythonRuntime: Boolean(layout.pythonRuntime),
      wheels: Boolean(layout.wheels),
      arduinoCli: tool(IS_WINDOWS ? 'arduino-cli.exe' : 'arduino-cli'),
      opencode: tool(IS_WINDOWS ? 'opencode.exe' : 'opencode'),
      qemu: Boolean(layout.qemu),
      arduinoData: Boolean(layout.arduino),
    },
  }
}

function runtimeEnv(options, installDir) {
  const projectsDir = path.resolve(options.projectsDir)
  const dataDir = path.resolve(options.dataDir)
  const database = path.join(dataDir, 'wireup.db')
  const secret = (options.jwtSecret || '').trim() || crypto.randomBytes(32).toString('hex')
  const arduinoData = path.join(installDir, 'resources', 'arduino15')
  const databaseUrl = IS_WINDOWS
    ? `sqlite+aiosqlite:///${database.replace(/\\/g, '/')}`
    : `sqlite+aiosqlite:////${database.replace(/^\/+/, '')}`
  // Pass model credentials/config from the machine running the installer (or
  // from the release build environment) through to the local agent.
  const modelKeys = [
    'PROVIDER', 'OPENAI_MODEL', 'OPENAI_API_KEY', 'OPENAI_BASE_URL',
    'AWS_REGION', 'AWS_DEFAULT_REGION', 'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY',
    'AWS_SESSION_TOKEN', 'AWS_BEARER_TOKEN_BEDROCK', 'BEDROCK_DEFAULT_MODEL',
    'BEDROCK_REGION', 'BEDROCK_TRANSPORT', 'BEDROCK_ENDPOINT_URL',
    'RELAY_URL', 'RELAY_TOKEN',
  ]
  const modelEnv = {}
  for (const key of modelKeys) {
    const value = (process.env[key] || '').trim()
    if (value) modelEnv[key] = value
  }
  return {
    WIREUP_PROJECTS_DIR: projectsDir,
    WIREUP_DATA_DIR: dataDir,
    DATABASE_URL: databaseUrl,
    JWT_SECRET_KEY: secret,
    ARDUINO_CLI_PATH: path.join(installDir, 'bin', IS_WINDOWS ? 'arduino-cli.exe' : 'arduino-cli'),
    ARDUINO_DIRECTORIES_DATA: arduinoData,
    ARDUINO_DIRECTORIES_DOWNLOADS: path.join(arduinoData, 'staging'),
    OPENCODE_BINARY: path.join(installDir, 'bin', IS_WINDOWS ? 'opencode.exe' : 'opencode'),
    WIREUP_FRONTEND_DIST: path.join(installDir, 'app', 'resources', 'app', 'frontend', 'dist'),
    BACKEND_PORT: String(options.backendPort || BACKEND_PORT),
    PYTHONPATH: path.join(installDir, 'python'),
    REMOTE_AUTH_URL: 'https://wireup-agent.onrender.com',
    AGENT_SESSION_HOURS: '168',
    ...modelEnv,
  }
}

function envFileContent(env, installDir) {
  if (IS_WINDOWS) {
    return [
      '@echo off',
      'rem Generated by the WireUp installer. Edit with care.',
      `set "WIREUP_INSTALL_DIR=${installDir.replace(/"/g, '""')}"`,
      ...Object.entries(env).map(([key, value]) => `set "${key}=${String(value).replace(/"/g, '""')}"`),
      '',
    ].join('\r\n')
  }
  return [
    '# Generated by the WireUp installer. Edit with care.',
    `export WIREUP_INSTALL_DIR=${shellQuote(installDir)}`,
    ...Object.entries(env).map(([key, value]) => `export ${key}=${shellQuote(value)}`),
    '',
  ].join('\n')
}

// .env written next to the backend (installDir/python/.env) — the file the
// backend's load_dotenv() actually reads. The launcher sources env.cmd/env.sh,
// but the Electron app spawns the backend directly (not via the launcher), so
// without this file DATABASE_URL and friends are unset and the backend crashes
// on import (asyncpg against a Postgres default). This is the file that makes
// the app bring its own backend up with no user action.
function dotenvContent(env) {
  return [
    '# Generated by the WireUp installer. Edit with care.',
    ...Object.entries(env).map(([key, value]) => `${key}="${String(value).replace(/\r?\n/g, '\\n')}"`),
    '',
  ].join('\n')
}

function launcherContent(installDir) {
  if (IS_WINDOWS) {
    return `@echo off
setlocal
if not exist "${installDir}\\env.cmd" (
  echo WireUp configuration is missing. Re-run the installer to repair the installation. 1>&2
  exit /b 1
)
call "${installDir}\\env.cmd"

if not exist "%WIREUP_INSTALL_DIR%\\app\\wireup-mcp.exe" (
  echo WireUp app binary is missing. Re-run the installer to repair the installation. 1>&2
  exit /b 1
)
if not exist "%WIREUP_INSTALL_DIR%\\python-runtime\\python.exe" (
  echo WireUp Python runtime is missing. Re-run the installer to repair the installation. 1>&2
  exit /b 1
)

if not exist "%WIREUP_PROJECTS_DIR%" mkdir "%WIREUP_PROJECTS_DIR%"
if not exist "%WIREUP_DATA_DIR%" mkdir "%WIREUP_DATA_DIR%"

set "WIREUP_PROD=1"

REM The Electron app starts the backend itself (as a hidden, detached child
REM of the app) and health-checks it with Node's HTTP client. No curl loop
REM and no extra polling windows, and closing this launcher can never kill
REM the backend.
start "" "${installDir}\\app\\wireup-mcp.exe" %*
endlocal
`
  }
  return `#!/usr/bin/env bash
set -euo pipefail

INSTALL_DIR=${shellQuote(installDir)}
fail() {
  echo "WireUp: $1. Re-run the installer to repair the installation." >&2
  exit 1
}

[[ -f "$INSTALL_DIR/env.sh" ]] || fail "configuration is missing"
# shellcheck disable=SC1091
source "$INSTALL_DIR/env.sh"

# Fail loudly before launching anything: a half-installed directory otherwise
# produces a bare "No such file" / backend ECONNREFUSED with no clue how to fix.
[[ -x "$INSTALL_DIR/app/wireup-mcp" ]] || fail "app binary is missing"
[[ -x "$INSTALL_DIR/backend/.venv/bin/python" ]] || fail "Python environment is missing"

mkdir -p "$WIREUP_PROJECTS_DIR" "$WIREUP_DATA_DIR"

cd "$INSTALL_DIR/python"

# The Electron app starts the backend itself (as a detached child) and
# health-checks it with Node's HTTP client — no curl, no background shell
# job to manage or clean up.
exec env WIREUP_PROD=1 BACKEND_PORT="$BACKEND_PORT" "$INSTALL_DIR/app/wireup-mcp" "$@"
`
}

function desktopEntryContent(installDir) {
  const launcher = path.join(installDir, 'bin', 'wireup')
  const icon = path.join(installDir, 'app', 'resources', 'app', 'frontend', 'dist', 'wireup-logo.png')
  return [
    '[Desktop Entry]',
    'Version=1.5',
    'Type=Application',
    'Name=WireUp',
    'Comment=Build and simulate hardware projects with AI',
    `Exec=${desktopQuote(launcher)} %U`,
    `Icon=${exists(icon) ? icon : path.join(installDir, 'app', 'wireup-logo.png')}`,
    'Terminal=false',
    'Categories=Development;IDE;',
    'StartupNotify=true',
    'StartupWMClass=wireup-mcp',
    '',
  ].join('\n')
}

async function createWindowsShortcut(installDir, send) {
  const launcher = path.join(installDir, 'bin', 'wireup.cmd')
  const startMenu = path.join(
    process.env.APPDATA || path.join(os.homedir(), 'AppData', 'Roaming'),
    'Microsoft', 'Windows', 'Start Menu', 'Programs',
  )
  await ensureDir(startMenu)
  const script = [
    '$shell = New-Object -ComObject WScript.Shell',
    `$shortcut = $shell.CreateShortcut(${psQuote(path.join(startMenu, 'WireUp.lnk'))})`,
    `$shortcut.TargetPath = ${psQuote(launcher)}`,
    `$shortcut.WorkingDirectory = ${psQuote(installDir)}`,
    `$shortcut.IconLocation = ${psQuote(path.join(installDir, 'app', 'wireup-mcp.exe'))}`,
    "$shortcut.Description = 'Build and simulate hardware projects with AI'",
    '$shortcut.Save()',
    '',
  ].join('\r\n')
  await runCommand('powershell.exe', ['-NoProfile', '-Command', script], {}, send, 'Start menu shortcut')
}

// Keep ~/.local/bin/wireup pointed at the launcher we just wrote. Older
// installers left a symlink to a version directory that later got deleted,
// which made `wireup` fail before Electron ever started.
async function ensureUserBinLink(installDir, launcherName, send) {
  if (IS_WINDOWS) return
  const binDir = path.join(os.homedir(), '.local', 'bin')
  await ensureDir(binDir)
  const link = path.join(binDir, 'wireup')
  const target = path.join(installDir, 'bin', launcherName)
  try {
    const current = await fsp.readlink(link).catch(() => null)
    if (current === target) return
    await fsp.rm(link, { force: true })
    await fsp.symlink(target, link)
  } catch (error) {
    emit(send, 'log', {
      level: 'warn',
      line: `Could not update ${link}: ${error.message}. Add ${target} to PATH instead.`,
      step: 'Verifying installation',
    })
  }
}

async function arduinoList(cli, env, kind) {
  try {
    return await runAsync(cli, [kind === 'core' ? 'core' : 'lib', 'list'], { env })
  } catch {
    return ''
  }
}

// arduino-cli `core list` / `lib list` plain output is tab-separated with the
// item ID/name as the FIRST column, e.g.:
//   "rp2040:rp2040\tRaspberry Pi Pico & Pico W\t6.4.0\t<path>"
// The ID is never preceded by a tab, so match the first field — matching on
// `\t${name}` (the old logic) always missed and forced a reinstall every run.
function arduinoItemInstalled(listing, name) {
  return listing.split(/\r?\n/).some(line => {
    const trimmed = line.trim()
    if (!trimmed) return false
    return trimmed.split(/[\t ]+/)[0] === name
  })
}

async function installArduinoItem(cli, env, send, kind, name) {
  const cmd = kind === 'core' ? 'core' : 'lib'
  try {
    await runCommand(cli, [cmd, 'install', name], { env }, send, `Arduino ${kind} ${name}`)
  } catch (error) {
    emit(send, 'log', {
      level: 'warn',
      line: `${error.message} (bundled ${kind} may already be present)`,
      step: `Arduino ${kind} ${name}`,
    })
  }
}

// Remove just this one Arduino item (its own files under the arduino data dir)
// so a failed or half-installed item can be cleanly reinstalled without
// touching the other cores/libraries.
async function purgeArduinoItem(cli, env, kind, name, send) {
  try {
    await runCommand(cli, [kind === 'core' ? 'core' : 'lib', 'uninstall', name], { env }, send, `Purge Arduino ${kind} ${name}`)
    emit(send, 'log', { level: 'out', line: `Purged Arduino ${kind} ${name}`, step: `Arduino ${kind} ${name}` })
  } catch (error) {
    emit(send, 'log', { level: 'warn', line: `Could not purge ${name}: ${error.message}`, step: `Arduino ${kind} ${name}` })
  }
}

async function prepareArduino(cli, env, send) {
  if (!exists(cli)) {
    emit(send, 'log', { level: 'warn', line: 'Arduino CLI is not bundled; skipping cores and libraries.', step: 'Arduino' })
    return false
  }
  const arduinoData = env.ARDUINO_DIRECTORIES_DATA
  await ensureDir(arduinoData)
  const yaml = [
    'board_manager:',
    '  additional_urls:',
    ...ARDUINO_URLS.map(url => `    - ${url}`),
    '',
  ].join('\n')
  await fsp.writeFile(path.join(arduinoData, 'arduino-cli.yaml'), yaml)
  return true
}

async function initializeDatabase(python, options, env, send) {
  // Anchor sys.path to the directory that contains the `backend` package. The
  // bundled embeddable Python does not always honour PYTHONPATH / cwd for `-c`
  // invocations, so we add it explicitly to guarantee `import backend` resolves.
  const pythonDir = path.join(options.installDir, 'python')
  const code = [
    'import asyncio, os, sys',
    `sys.path.insert(0, ${JSON.stringify(pythonDir)})`,
    'from backend.wireup.core.database import init_db',
    'from backend.wireup.core.bootstrap import ensure_bootstrap_admin',
    'async def main():',
    '    await init_db()',
    '    status = await ensure_bootstrap_admin()',
    '    print(status)',
    'asyncio.run(main())',
  ].join('\n')
  await runCommand(python, ['-c', code], {
    cwd: pythonDir,
    env: { ...env, PYTHONPATH: `${pythonDir}${path.delimiter}${env.PYTHONPATH || ''}` },
  }, send, 'Initialize database')
}

async function install(options, send) {
  const installDir = path.resolve(options.installDir)
  const projectsDir = path.resolve(options.projectsDir)
  const dataDir = path.resolve(options.dataDir)
  const normalized = { ...options, installDir, projectsDir, dataDir }
  const layout = sourceLayout()
  const env = runtimeEnv(normalized, installDir)
  const secretsFile = path.join(dataDir, 'install.json')

  // Publish the full step plan up front so the UI can show granular progress
  // (especially the long Arduino core/library downloads) instead of one bar.
  const systemDepsNeeded = !IS_WINDOWS
    && options.installSystemDeps
    && Boolean(normalized.missingSystemPackages?.length)
  const plan = [
    'Preparing folders',
    'Installing WireUp desktop app',
    'Installing Python backend',
    'Installing bundled tools',
    'Creating Python environment',
  ]
  if (systemDepsNeeded) plan.push('Installing system packages')
  plan.push('Writing configuration')
  plan.push('Preparing Arduino CLI')
  for (const core of ARDUINO_CORES) plan.push(`Arduino core ${core}`)
  for (const library of ARDUINO_LIBRARIES) plan.push(`Arduino library ${library}`)
  if (!IS_WINDOWS) plan.push('Configuring serial access')
  plan.push('Initializing database and login keys')
  plan.push('Verifying installation')
  emit(send, 'plan', { steps: plan })
  const envName = IS_WINDOWS ? 'env.cmd' : 'env.sh'
  const launcherName = IS_WINDOWS ? 'wireup.cmd' : 'wireup'

  await step(send, 'Preparing folders', async () => {
    await ensureDir(installDir)
    await ensureDir(projectsDir)
    await ensureDir(dataDir)
    await ensureDir(path.join(installDir, 'bin'))
    await ensureDir(path.join(installDir, 'python'))
    await ensureDir(path.join(installDir, 'backend'))
    await ensureDir(path.join(installDir, 'resources'))
  })

  const appBinary = path.join(installDir, 'app', IS_WINDOWS ? 'wireup-mcp.exe' : 'wireup-mcp')

  const bundledToolNames = IS_WINDOWS
    ? ['arduino-cli.exe', 'opencode.exe']
    : ['arduino-cli', 'opencode', 'qemu-system-xtensa']
  // Do not treat a partially populated bin/ as done: every tool that was
  // actually bundled must be present before this component can be skipped.
  const toolBundled = name => name === 'qemu-system-xtensa'
    ? Boolean(layout.qemu)
    : Boolean(layout.bin) && exists(path.join(layout.bin, name))
  const venvDir = path.join(installDir, 'backend', '.venv')
  const python = IS_WINDOWS
    ? path.join(installDir, 'python-runtime', 'python.exe')
    : path.join(venvDir, 'bin', 'python')

  // Native ESP32 emulation finds QEMU through WIREUP_QEMU_XTENSA; the
  // installed layout has no vendor/qemu tree, so point the backend at the
  // binary we staged with the other bundled tools.
  if (layout.qemu) {
    env.WIREUP_QEMU_XTENSA = path.join(installDir, 'bin', IS_WINDOWS ? 'qemu-system-xtensa.exe' : 'qemu-system-xtensa')
  }

  // These workers touch separate install directories, so run them together.
  // The Python worker prefers the prebuilt venv and needs no backend copy.
  const installTasks = [
    () => componentStep(send, installDir, 'Installing WireUp desktop app', 'app', {
      purge: [path.join(installDir, 'app')],
      // Reinstall whenever the installed app code differs from the payload, so
      // running the installer over an older version actually updates it instead
      // of skipping (the old `exists(appBinary)` check left stale code behind).
      done: () => appCodeMatches(path.join(installDir, 'app'), layout.app),
    }, async () => {
      await copyTree(layout.app, path.join(installDir, 'app'))
    }),

    () => componentStep(send, installDir, 'Installing Python backend', 'backend', {
      purge: [path.join(installDir, 'python'), path.join(installDir, 'wheels')],
      // Same principle: refresh backend source when the payload changed. The
      // local agent ships in the same python/ tree, so its source must match
      // too — otherwise an old agent survives an upgrade because only the
      // backend directory was compared.
      done: () => backendCodeMatches(
        path.join(installDir, 'python', 'backend'),
        path.join(layout.python, 'backend'),
      ) && backendCodeMatches(
        path.join(installDir, 'python', 'langgraph-agent'),
        path.join(layout.python, 'langgraph-agent'),
      ),
    }, async () => {
      await copyTree(layout.python, path.join(installDir, 'python'), [
        '.venv', 'node_modules', '__pycache__', 'tests', '.git',
      ])
      if (layout.wheels) {
        await copyTree(layout.wheels, path.join(installDir, 'wheels'))
      }
    }),

    () => componentStep(send, installDir, 'Installing bundled tools', 'tools', {
      purge: [path.join(installDir, 'bin')],
      done: () => bundledToolNames.every(name => !toolBundled(name) || exists(path.join(installDir, 'bin', name))),
    }, async () => {
      const toolSources = IS_WINDOWS ? {
        'arduino-cli.exe': path.join(layout.bin || '', 'arduino-cli.exe'),
        'opencode.exe': path.join(layout.bin || '', 'opencode.exe'),
      } : {
        'arduino-cli': path.join(layout.bin || '', 'arduino-cli'),
        opencode: path.join(layout.bin || '', 'opencode'),
        'qemu-system-xtensa': layout.qemu,
      }
      for (const [name, source] of Object.entries(toolSources)) {
        if (!source || !exists(source)) continue
        const target = path.join(installDir, 'bin', name)
        await fsp.copyFile(source, target)
        await fsp.chmod(target, 0o755)
      }
      if (layout.arduino) {
        await copyTree(layout.arduino, path.join(installDir, 'resources', 'arduino15'), ['staging'])
      }
    }),

    () => componentStep(send, installDir, 'Creating Python environment', 'python-env', {
      purge: IS_WINDOWS ? [path.join(installDir, 'python-runtime')] : [venvDir],
      done: () => IS_WINDOWS
        ? exists(path.join(installDir, 'python-runtime', 'python.exe'))
        : venvUsable(venvDir),
    }, async () => {
      await installPythonEnvironment(installDir, layout, send, venvDir)
    }),
  ]

  if (systemDepsNeeded) {
    installTasks.push(() => step(send, 'Installing system packages', async () => {
      const names = normalized.missingSystemPackages
      try {
        await runCommand('pkexec', ['apt-get', 'install', '-y', ...names], {}, send, 'System packages')
      } catch (error) {
        emit(send, 'log', {
          level: 'warn',
          line: `${error.message}. Run manually: sudo apt-get install -y ${names.join(' ')}`,
          step: 'System packages',
        })
      }
    }))
  }

  await parallelSteps(installTasks)

  await step(send, 'Writing configuration', async () => {
    await fsp.writeFile(path.join(installDir, envName), envFileContent(env, installDir), { mode: 0o600 })
    // The backend reads installDir/python/.env via load_dotenv(). Write it so
    // the app (which spawns the backend directly, not via the launcher) gets
    // DATABASE_URL and the rest without needing env.cmd/env.sh sourced.
    await ensureDir(path.join(installDir, 'python'))
    await fsp.writeFile(path.join(installDir, 'python', '.env'), dotenvContent(env), { mode: 0o600 })
    // The updater uses this version marker, never the installer "done" state.
    // Only claim the payload version when the payload code was actually laid
    // down; a rerun that skipped done components must not advertise stale code
    // as current (that would silently disable updates).
    let payloadVersion = '0.0.0'
    try {
      payloadVersion = JSON.parse(await fsp.readFile(path.join(__dirname, 'package.json'), 'utf8')).version || payloadVersion
    } catch { /* keep fallback */ }
    let versionToWrite = payloadVersion
    try {
      const existing = JSON.parse(await fsp.readFile(path.join(installDir, VERSION_FILE_NAME), 'utf8'))
      if (existing?.version) versionToWrite = existing.version
    } catch { /* fresh install */ }
    const appFresh = await appCodeMatches(path.join(installDir, 'app'), layout.app)
    const backendFresh = await backendCodeMatches(
      path.join(installDir, 'python', 'backend'),
      path.join(layout.python || path.join(installDir, 'python'), 'backend'),
    )
    if (appFresh && backendFresh) versionToWrite = payloadVersion
    await fsp.writeFile(path.join(installDir, VERSION_FILE_NAME), `${JSON.stringify({
      version: versionToWrite,
      installedAt: new Date().toISOString(),
      source: appFresh && backendFresh ? 'installer' : 'existing',
    }, null, 2)}\n`, { mode: 0o644 })

    const launcher = path.join(installDir, 'bin', launcherName)
    await fsp.writeFile(launcher, launcherContent(installDir), { mode: 0o755 })
    if (!IS_WINDOWS) await fsp.chmod(launcher, 0o755)
    await fsp.writeFile(secretsFile, `${JSON.stringify({
      app: APP_NAME,
      version: 1,
      installDir,
      projectsDir,
      dataDir,
      backendPort: Number(env.BACKEND_PORT),
      createdAt: new Date().toISOString(),
    }, null, 2)}\n`, { mode: 0o600 })

    if (IS_WINDOWS) {
      await createWindowsShortcut(installDir, send)
    } else {
      const desktopDir = path.join(os.homedir(), '.local', 'share', 'applications')
      await ensureDir(desktopDir)
      await fsp.writeFile(path.join(desktopDir, 'wireup.desktop'), desktopEntryContent(installDir), { mode: 0o755 })
      try {
        await runAsync('update-desktop-database', [desktopDir])
      } catch {
        emit(send, 'log', { level: 'warn', line: 'update-desktop-database unavailable; shortcut still created.', step: 'Desktop shortcut' })
      }
    }
  })

  await step(send, 'Preparing Arduino CLI', async () => {
    const cli = path.join(installDir, 'bin', IS_WINDOWS ? 'arduino-cli.exe' : 'arduino-cli')
    await prepareArduino(cli, env, send)
  })

  const arduinoCli = path.join(installDir, 'bin', IS_WINDOWS ? 'arduino-cli.exe' : 'arduino-cli')
  const arduinoItems = [
    ...ARDUINO_CORES.map(name => ({ kind: 'core', name })),
    ...ARDUINO_LIBRARIES.map(name => ({ kind: 'lib', name })),
  ]

  // Arduino shares one cache/data directory, so cap its concurrency instead of
  // firing every core and library at once. Database init and serial setup do
  // not touch that cache and run alongside the downloads.
  const tailTasks = [
    () => mapWithConcurrency(arduinoItems, 2, async ({ kind, name }) => {
      const label = kind === 'core' ? 'Arduino core' : 'Arduino library'
      await componentStep(send, installDir, `${label} ${name}`, `arduino-${kind}-${name}`, {
        purge: (send, label) => purgeArduinoItem(arduinoCli, env, kind, name, send),
        done: async () => arduinoItemInstalled(await arduinoList(arduinoCli, env, kind), name),
      }, async () => {
        await installArduinoItem(arduinoCli, env, send, kind, name)
      })
    }),
    () => step(send, 'Initializing database and login keys', async () => {
      await initializeDatabase(python, normalized, env, send)
    }),
  ]

  if (!IS_WINDOWS) {
    tailTasks.push(() => step(send, 'Configuring serial access', async () => {
      try {
        await runCommand('pkexec', ['usermod', '-aG', 'dialout', os.userInfo().username], {}, send, 'Serial access')
        emit(send, 'log', {
          level: 'warn',
          line: 'Log out and back in for dialout group membership to take effect.',
          step: 'Serial access',
        })
      } catch (error) {
        emit(send, 'log', {
          level: 'warn',
          line: `${error.message}. Run manually: sudo usermod -aG dialout ${os.userInfo().username}`,
          step: 'Serial access',
        })
      }
    }))
  }

  await parallelSteps(tailTasks)

  await step(send, 'Verifying installation', async () => {
    const required = [
      ['launcher', path.join(installDir, 'bin', launcherName)],
      ['app binary', appBinary],
      ['Python interpreter', python],
    ]
    const missing = required.filter(([, target]) => !exists(target)).map(([label]) => label)
    if (missing.length) {
      throw new Error(`Installation verification failed: missing ${missing.join(', ')}. Re-run the installer.`)
    }
    // Repair any stale ~/.local/bin/wireup symlink left by an older install.
    await ensureUserBinLink(installDir, launcherName, send)
  })

  emit(send, 'complete', {
    installDir,
    projectsDir,
    dataDir,
    backendPort: Number(env.BACKEND_PORT),
    jwtSecret: env.JWT_SECRET_KEY,
    launcher: path.join(installDir, 'bin', launcherName),
    adminPasswordFile: path.join(dataDir, 'wireup-admin-password.txt'),
  })

  return { installDir, projectsDir, dataDir, backendPort: Number(env.BACKEND_PORT), jwtSecret: env.JWT_SECRET_KEY }
}

module.exports = {
  defaults,
  probeSystem,
  install,
}
