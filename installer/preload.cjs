'use strict'

const { contextBridge, ipcRenderer } = require('electron')

contextBridge.exposeInMainWorld('wireupInstaller', {
  defaults: () => ipcRenderer.invoke('installer:defaults'),
  probe: () => ipcRenderer.invoke('installer:probe'),
  chooseDirectory: options => ipcRenderer.invoke('installer:choose-directory', options),
  install: options => ipcRenderer.invoke('installer:install', options),
  launch: options => ipcRenderer.invoke('installer:launch', options),
  openPath: target => ipcRenderer.invoke('installer:open-path', target),
  onEvent: callback => {
    const listener = (_event, message) => callback(message)
    ipcRenderer.on('installer:event', listener)
    return () => ipcRenderer.removeListener('installer:event', listener)
  },
})
