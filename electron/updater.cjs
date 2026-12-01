'use strict'

/**
 * In-app updater for installed WireUp desktop apps.
 *
 * The installer is a one-time delivery mechanism. Every release publishes a
 * small update bundle plus a signed-by-HTTPS manifest on GitHub Releases. This
 * module checks that manifest, verifies the SHA-256 of the download, and
 * replaces only code-bearing files (frontend dist, backend, agent, Electron
 * asar). User projects, Python environments, Arduino cores and .env secrets
 * are never touched.
 */

const fs = require('fs')
const path = require('path')
const http = require('http')
const https = require('https')
const crypto = require('crypto')
const { spawnSync } = require('child_process')
const { app } = require('electron')

const REPO = process.env.WIREUP_UPDATE_REPO || 'MKSubrahmanya12345/wireup-myagent'
const VERSION_FILE = 'wireup-version.json'
const MAX_REDIRECTS = 5

function exists(target) {
  try { fs.accessSync(target, fs.constants.F_OK); return true } catch { return false }
}

function installDir() {
  if (process.env.WIREUP_INSTALL_DIR) return path.resolve(process.env.WIREUP_INSTALL_DIR)
  return app.isPackaged ? path.dirname(process.resourcesPath) : path.join(__dirname, '..')
}

function dataDir() {
  if (process.env.WIREUP_DATA_DIR) return path.resolve(process.env.WIREUP_DATA_DIR)
  return app.getPath('userData')
}

function versionFilePath() {
  return path.join(installDir(), VERSION_FILE)
}

function manifestName() {
  if (process.platform === 'win32') return 'update-manifest-windows.json'
  if (process.platform === 'darwin') return 'update-manifest-darwin.json'
  return 'update-manifest-linux.json'
}

function manifestUrl() {
  return (process.env.WIREUP_UPDATE_MANIFEST_URL || '').trim()
    || `https://github.com/${REPO}/releases/latest/download/${manifestName()}`
}

function installedVersion() {
  try {
    const parsed = JSON.parse(fs.readFileSync(versionFilePath(), 'utf8'))
    if (parsed && typeof parsed.version === 'string' && parsed.version.trim()) {
      return parsed.version.trim()
    }
  } catch { /* older installs have no version file */ }
  return app.getVersion()
}

function compareVersions(left, right) {
  const parse = (value) => String(value || '0').split(/[.-]/).map(part => {
    const numeric = Number.parseInt(part, 10)
    return Number.isFinite(numeric) ? numeric : 0
  })
  const a = parse(left)
  const b = parse(right)
  for (let index = 0; index < Math.max(a.length, b.length); index += 1) {
    const delta = (a[index] || 0) - (b[index] || 0)
    if (delta !== 0) return delta > 0 ? 1 : -1
  }
  return 0
}

function fetchStream(rawUrl, redirects = 0) {
  return new Promise((resolve, reject) => {
    let url
    try { url = new URL(rawUrl) } catch (error) { reject(new Error(`Invalid update URL: ${error.message}`)); return }
    const transport = url.protocol === 'https:' ? https : url.protocol === 'http:' ? http : null
    if (!transport) { reject(new Error(`Unsupported update URL protocol: ${url.protocol}`)); return }
    const request = transport.get(url, {
      headers: { 'User-Agent': 'WireUp-Updater/1.0', Accept: '*/*' },
    }, (response) => {
      const status = response.statusCode || 0
      if ([301, 302, 303, 307, 308].includes(status) && response.headers.location) {
        response.resume()
        if (redirects >= MAX_REDIRECTS) { reject(new Error('Too many redirects while checking for updates.')); return }
        const next = new URL(response.headers.location, url).toString()
        resolve(fetchStream(next, redirects + 1))
        return
      }
      if (status < 200 || status >= 300) {
        response.resume()
        reject(new Error(`Update server returned HTTP ${status}.`))
        return
      }
      resolve(response)
    })
    request.setTimeout(30000, () => request.destroy(new Error('Update request timed out.')))
    request.on('error', reject)
  })
}

async function requestJson(url) {
  const response = await fetchStream(url)
  const chunks = []
  let size = 0
  for await (const chunk of response) {
    size += chunk.length
    if (size > 2 * 1024 * 1024) throw new Error('Update manifest is too large.')
    chunks.push(chunk)
  }
  try {
    return JSON.parse(Buffer.concat(chunks).toString('utf8'))
  } catch {
    throw new Error('Update manifest was not valid JSON.')
  }
}

async function downloadFile(url, destination) {
  const response = await fetchStream(url)
  const hash = crypto.createHash('sha256')
  await new Promise((resolve, reject) => {
    const output = fs.createWriteStream(destination)
    response.on('data', (chunk) => hash.update(chunk))
    response.on('error', reject)
    output.on('error', reject)
    output.on('finish', resolve)
    response.pipe(output)
  })
  return hash.digest('hex')
}

function escapePowerShell(value) {
  return String(value).replace(/'/g, "''")
}

function extractArchive(archive, target) {
  fs.mkdirSync(target, { recursive: true })
  let result
  if (archive.toLowerCase().endsWith('.zip')) {
    const powershell = process.platform === 'win32' ? 'powershell.exe' : 'powershell'
    const script = `$ErrorActionPreference='Stop'; Expand-Archive -LiteralPath '${escapePowerShell(archive)}' -DestinationPath '${escapePowerShell(target)}' -Force`
    result = spawnSync(powershell, ['-NoProfile', '-NonInteractive', '-Command', script], {
      encoding: 'utf8', timeout: 600000, windowsHide: true,
    })
  } else {
    result = spawnSync('tar', ['-xzf', archive, '-C', target], {
      encoding: 'utf8', timeout: 600000, windowsHide: true,
    })
  }
  if (result.error || result.status !== 0) {
    throw new Error(`Could not extract update bundle: ${result.stderr?.trim() || result.error?.message || `exit ${result.status}`}`)
  }
}

function stageRoot(stage) {
  if (exists(path.join(stage, 'app'))) return stage
  for (const entry of fs.readdirSync(stage, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue
    const candidate = path.join(stage, entry.name)
    if (exists(path.join(candidate, 'app'))) return candidate
  }
  throw new Error('Update bundle did not contain the expected app/ directory.')
}

function skipName(name) {
  return name === '.env'
    || name === '__pycache__'
    || name === 'data'
    || name === '.DS_Store'
    || name.endsWith('.pyc')
    || name.endsWith('.pyo')
}

function copyTree(source, destination, options = {}) {
  if (!exists(source)) return false
  if (options.replace) fs.rmSync(destination, { recursive: true, force: true })
  fs.mkdirSync(destination, { recursive: true })
  for (const entry of fs.readdirSync(source, { withFileTypes: true })) {
    if (skipName(entry.name)) continue
    const from = path.join(source, entry.name)
    const to = path.join(destination, entry.name)
    if (entry.isDirectory()) {
      copyTree(from, to)
    } else if (entry.isFile()) {
      fs.copyFileSync(from, to)
      try { fs.chmodSync(to, fs.statSync(from).mode & 0o777) } catch { /* Windows ignores mode */ }
    }
  }
  return true
}

function hashFile(file) {
  if (!exists(file)) return ''
  try { return crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex') } catch { return '' }
}

function requirementsChanged(root, install) {
  const pairs = [
    ['python/backend/requirements.txt', 'python/backend/requirements.txt'],
    ['python/langgraph-agent/requirements.txt', 'python/langgraph-agent/requirements.txt'],
  ]
  return pairs.some(([from, to]) => {
    const staged = hashFile(path.join(root, from))
    return Boolean(staged) && staged !== hashFile(path.join(install, to))
  })
}

function installRequirements(root, install, python, wheelsDir) {
  if (!python || (!exists(python) && !/^python/i.test(path.basename(python)))) {
    return ['Skipped dependency install: no Python interpreter was available.']
  }
  const requirements = [
    path.join(root, 'python', 'backend', 'requirements.txt'),
    path.join(root, 'python', 'langgraph-agent', 'requirements.txt'),
  ].filter(exists)
  if (!requirements.length) return ['No updated requirements.txt files in this bundle.']

  const logs = []
  const offline = Boolean(wheelsDir && exists(wheelsDir))
  for (const requirement of requirements) {
    const base = ['-m', 'pip', 'install']
    const offlineArgs = offline ? [...base, '--no-index', '--find-links', wheelsDir, '-r', requirement] : [...base, '-r', requirement]
    let result = spawnSync(python, offlineArgs, {
      cwd: install, env: { ...process.env, PYTHONPATH: path.join(install, 'python') },
      encoding: 'utf8', timeout: 600000, windowsHide: true,
    })
    if (result.status !== 0 && offline) {
      logs.push('Bundled wheels could not satisfy the new requirements; retrying online.')
      result = spawnSync(python, [...base, '-r', requirement], {
        cwd: install, env: { ...process.env, PYTHONPATH: path.join(install, 'python') },
        encoding: 'utf8', timeout: 600000, windowsHide: true,
      })
    }
    if (result.status !== 0) {
      throw new Error(`Dependency install failed for ${path.basename(path.dirname(requirement))}: ${result.stderr?.trim() || result.error?.message || `exit ${result.status}`}`)
    }
    logs.push(`Updated dependencies from ${path.relative(root, requirement)}.`)
  }
  return logs
}

function writeInstalledVersion(version) {
  const file = versionFilePath()
  fs.mkdirSync(path.dirname(file), { recursive: true })
  fs.writeFileSync(file, `${JSON.stringify({
    version,
    updatedAt: new Date().toISOString(),
  }, null, 2)}\n`, { mode: 0o644 })
}

async function checkForUpdate() {
  const currentVersion = installedVersion()
  try {
    const manifest = await requestJson(manifestUrl())
    if (!manifest || typeof manifest.version !== 'string' || !manifest.artifact?.url || !manifest.artifact?.sha256) {
      throw new Error('Update manifest is missing required fields.')
    }
    return {
      ok: true,
      currentVersion,
      latestVersion: manifest.version,
      updateAvailable: compareVersions(manifest.version, currentVersion) > 0,
      notes: manifest.notes || manifest.components?.join(', ') || '',
      manifest,
    }
  } catch (error) {
    return { ok: false, currentVersion, error: error?.message || String(error) }
  }
}

async function applyUpdate(options = {}) {
  const check = await checkForUpdate()
  if (!check.ok) throw new Error(check.error || 'Could not check for updates.')
  if (!check.updateAvailable) {
    return { ok: true, upToDate: true, version: check.currentVersion }
  }

  const manifest = check.manifest
  const updateDir = path.join(dataDir(), 'updates')
  fs.mkdirSync(updateDir, { recursive: true })
  let fileName = manifest.artifact.fileName
  try { fileName = path.basename(new URL(manifest.artifact.url).pathname) || fileName } catch { /* keep provided name */ }
  const archive = path.join(updateDir, fileName)
  const stage = path.join(updateDir, `stage-${Date.now()}`)

  const actualHash = await downloadFile(manifest.artifact.url, archive)
  if (actualHash.toLowerCase() !== String(manifest.artifact.sha256).toLowerCase()) {
    throw new Error('Update download failed its SHA-256 check. Nothing was changed.')
  }
  extractArchive(archive, stage)

  const root = stageRoot(stage)
  const install = installDir()
  let stopped = false
  try {
    if (typeof options.stopServices === 'function') {
      await options.stopServices()
      stopped = true
    }

    // The running app cannot replace its own asar on Windows. Stage it for the
    // automatic relaunch; main.cjs swaps it before the next window is created.
    const stagedAsar = path.join(root, 'app', 'resources', 'app.asar')
    const installedAsar = path.join(install, 'app', 'resources', 'app.asar')
    let shellUpdatePending = false
    if (exists(stagedAsar) && exists(path.dirname(installedAsar))) {
      fs.copyFileSync(stagedAsar, installedAsar + '.next')
      shellUpdatePending = compareVersions(manifest.version, app.getVersion()) > 0
    }

    // Compare before overwriting the installed requirements with new ones.
    const changed = requirementsChanged(root, install)

    copyTree(path.join(root, 'app', 'resources', 'app', 'frontend'), path.join(install, 'app', 'resources', 'app', 'frontend'), { replace: true })
    copyTree(path.join(root, 'app', 'resources', 'app', 'backend'), path.join(install, 'app', 'resources', 'app', 'backend'))
    copyTree(path.join(root, 'app', 'resources', 'app', 'langgraph-agent'), path.join(install, 'app', 'resources', 'app', 'langgraph-agent'))
    copyTree(path.join(root, 'python', 'backend'), path.join(install, 'python', 'backend'))
    copyTree(path.join(root, 'python', 'langgraph-agent'), path.join(install, 'python', 'langgraph-agent'))
    copyTree(path.join(root, 'python', 'frontend', 'public'), path.join(install, 'python', 'frontend', 'public'))

    const logs = changed
      ? installRequirements(root, install, options.python, path.join(install, 'wheels'))
      : ['Dependencies unchanged; Python environment left untouched.']

    writeInstalledVersion(manifest.version)
    try {
      fs.rmSync(stage, { recursive: true, force: true })
      fs.rmSync(archive, { force: true })
    } catch { /* best-effort cleanup */ }

    return {
      ok: true,
      version: manifest.version,
      previousVersion: check.currentVersion,
      requirementsUpdated: changed,
      shellUpdatePending,
      logs,
    }
  } catch (error) {
    if (stopped && typeof options.restartServices === 'function') options.restartServices()
    throw error
  }
}

/** Swap an asar staged by the previous update. Safe to call on every launch. */
function applyPendingShellUpdate() {
  if (!app.isPackaged) return { applied: false }
  const resources = process.resourcesPath
  const asar = path.join(resources, 'app.asar')
  const next = `${asar}.next`
  const backup = `${asar}.bak`
  if (!exists(next)) return { applied: false }
  try {
    if (exists(backup)) fs.rmSync(backup, { recursive: true, force: true })
    if (exists(asar)) fs.renameSync(asar, backup)
    try {
      fs.renameSync(next, asar)
    } catch (error) {
      if (exists(backup) && !exists(asar)) fs.renameSync(backup, asar)
      throw error
    }
    if (exists(backup)) fs.rmSync(backup, { recursive: true, force: true })
    return { applied: true }
  } catch (error) {
    console.warn(`[wireup-updater] could not apply staged app shell: ${error?.message || error}`)
    return { applied: false, error: error?.message || String(error) }
  }
}

function scheduleRelaunch(delayMs = 900) {
  setTimeout(() => {
    try {
      app.relaunch()
      app.exit(0)
    } catch (error) {
      console.warn(`[wireup-updater] could not relaunch automatically: ${error?.message || error}`)
    }
  }, delayMs)
}

module.exports = {
  checkForUpdate,
  applyUpdate,
  applyPendingShellUpdate,
  scheduleRelaunch,
  installedVersion,
  manifestUrl,
}
