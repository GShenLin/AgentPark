const { contextBridge, ipcRenderer } = require('electron')
contextBridge.exposeInMainWorld('desktopHud', {
  onUpdate: callback => ipcRenderer.on('hud:update', (_event, value) => callback(value)),
  stop: () => ipcRenderer.send('hud:stop'),
})
