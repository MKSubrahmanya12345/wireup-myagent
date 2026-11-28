'use strict'

const { app, BrowserWindow, ipcMain, dialog, shell } = require('electron')
const path = require('path')
const { defaults, probeSystem, install } = require('./installer.cjs')

let mainWindow = null

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1120,
    height: 820,
    minWidth: 900,
    minHeight: 680,
    title: 'WireUp Installer',
    backgroundColor: '#E8F3EA',
    webPreferences: {
      preload: path.join(__dirname, 'preload.cjs'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
    },
  })

  mainWindow.loadFile(path.join(__dirname, 'index.html'))

  mainWindow.on('closed', () => {
    mainWindow = null
  })
}

app.whenReady().then(() => {
  createWindow()
  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow()
  })
})

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit()
})

function send(event, payload) {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('installer:event', { event, payload })
  }
}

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
  const progress = (type, payload) => send(type, payload)
  try {
    const result = await install(options, progress)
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
    ? spawn('cmd.exe', ['/c', launcher], {
      detached: true,
      stdio: 'ignore',
      env: { ...process.env },
    })
    : spawn(launcher, [], {
      detached: true,
      stdio: 'ignore',
      env: { ...process.env },
    })
  child.unref()
  return true
})

ipcMain.handle('installer:open-path', async (_event, target) => shell.openPath(target))
