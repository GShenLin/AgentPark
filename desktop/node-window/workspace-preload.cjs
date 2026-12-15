const { contextBridge, ipcRenderer } = require('electron')

let restartState = 'idle'
let restartListener
ipcRenderer.on('workspace-window:restart-state', (_event, state) => {
  restartState = state
  restartListener?.(state)
})

let pendingNode
let nodeListener
ipcRenderer.on('workspace-window:open-node', (_event, target) => {
  if (nodeListener) nodeListener(target)
  else pendingNode = target
})

contextBridge.exposeInMainWorld('agentParkWorkspaceWindow', {
  close: () => ipcRenderer.send('workspace-window:close'),
  ...(process.platform === 'win32' ? {
    setCaptionTone: tone => ipcRenderer.send('workspace-window:caption-tone', tone),
  } : {}),
  onRestartChanged(listener) {
    restartListener = listener
    listener(restartState)
    return () => { if (restartListener === listener) restartListener = undefined }
  },
  onNodeRequested(listener) {
    nodeListener = listener
    if (pendingNode) {
      const target = pendingNode
      pendingNode = undefined
      listener(target)
    }
    return () => { if (nodeListener === listener) nodeListener = undefined }
  },
})
