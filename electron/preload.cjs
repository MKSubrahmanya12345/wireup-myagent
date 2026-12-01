'use strict'

const { contextBridge, ipcRenderer } = require('electron')

// Deliberately narrow: no Node, fs, process, or arbitrary IPC access.
contextBridge.exposeInMainWorld('isElectron', true)
contextBridge.exposeInMainWorld('wireupDesktop', {
  health: () => ipcRenderer.invoke('desktop:health'),
  openExternal: (url) => ipcRenderer.invoke('desktop:open-external', url),
  updateCheck: () => ipcRenderer.invoke('desktop:update:check'),
  updateApply: () => ipcRenderer.invoke('desktop:update:apply'),
})
