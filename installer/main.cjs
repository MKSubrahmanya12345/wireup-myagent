'use strict'

const { app, BrowserWindow } = require('electron')
const installer = require('./installer-ipc.cjs')

app.whenReady().then(() => {
  installer.register()
  installer.createWindow(__dirname)
  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) installer.createWindow(__dirname)
  })
})

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit()
})
