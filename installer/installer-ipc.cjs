'use strict'

/**
 * Installer UI window + IPC handlers, shared by the standalone installer app
 * and by the packaged WireUp app running with --installer. This keeps the
 * Linux installer UI identical to the Windows one without shipping a second
 * Electron binary: the existing packaged executable hosts the same renderer.
 */

const path = require('path')
const { BrowserWindow, ipcMain, dialog, shell } = require('electron')
const { defaults, probeSystem, install } = require('./installer.cjs')

let mainWindow = null
let registered = false

function send(event, payload) {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('installer:event', { event, payload })
  }
}

function createWindow(dir = __dirname) {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.show()
    mainWindow.focus()
    return mainWindow
  }
  mainWindow = new BrowserWindow({
    width: 1120,
    height: 820,
    minWidth: 900,
    minHeight: 680,
    title: 'WireUp Installer',
    backgroundColor: '#E8F3EA',
    webPreferences: {
      preload: path.join(dir, 'preload.cjs'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
    },
  })
  mainWindow.loadFile(path.join(dir, 'index.html'))
  mainWindow.on('closed', () => { mainWindow = null })
  return mainWindow
}

function register() {
  if (registered) return
  registered = true

  ipcMain.handle('installer:defaults', () => defaults())
  ipcMain.handle('installer:probe', () => probeSystem())
  ipcMain.handle('installer:choose-directory', async (_event, options = {}) => {
    const result = await dialog.showOpenDialog(mainWindow, {
      title: options.title || 'Choose a folder',
      defaultPath: options.defaultPath || defaults().installDir,
      properties: ['openDirectory', 'createDirectory', 'absolutePath'],
      buttonLabel: 'Use this folder',
    })
    if (result.canceled || !result.filePaths?.length) return null
    return result.filePaths[0]
  })
  ipcMain.handle('installer:install', async (_event, options) => {
    try {
      const result = await install(options, (type, payload) => send(type, payload))
      return { ok: true, ...result }
    } catch (error) {
      return { ok: false, error: error.message || String(error) }
    }
  })
  ipcMain.handle('installer:launch', async (_event, options) => {
    const { spawn } = require('child_process')
    const isWindows = process.platform === 'win32'
    const launcher = path.join(options.installDir, 'bin', isWindows ? 'wireup.cmd' : 'wireup')
    const child = isWindows
      ? spawn('cmd.exe', ['/c', launcher], { detached: true, stdio: 'ignore', env: { ...process.env } })
      : spawn(launcher, [], { detached: true, stdio: 'ignore', env: { ...process.env } })
    child.unref()
    return true
  })
  ipcMain.handle('installer:open-path', async (_event, target) => shell.openPath(target))
}

module.exports = { register, createWindow }
