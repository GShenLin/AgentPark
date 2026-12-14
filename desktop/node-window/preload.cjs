const { contextBridge, ipcRenderer } = require('electron')
const target = ipcRenderer.sendSync('node-window:target')
let requestedSessionId = target?.sessionId
const sessionListeners = new Set()
ipcRenderer.on('node-window:select-session', (_event, sessionId) => {
  requestedSessionId = sessionId
  for (const listener of sessionListeners) listener(sessionId)
})

contextBridge.exposeInMainWorld('agentParkNodeWindow', {
  target: Object.freeze(target),
  onSessionRequested(listener) {
    sessionListeners.add(listener)
    if (requestedSessionId) listener(requestedSessionId)
    return () => { sessionListeners.delete(listener) }
  },
  onVisibilityChanged(listener) {
    let subscribed = true, receivedUpdate = false
    const notify = (_event, visible) => { receivedUpdate = true; listener(visible) }
    ipcRenderer.on('node-window:visibility', notify)
    ipcRenderer.invoke('node-window:visibility').then(visible => {
      if (subscribed && !receivedUpdate) listener(visible)
    }).catch(error => {
      if (subscribed) console.error('Unable to read the node window visibility:', error)
    })
    return () => { subscribed = false; ipcRenderer.removeListener('node-window:visibility', notify) }
  },
  ready: () => ipcRenderer.send('node-window:ready'),
  fail: message => ipcRenderer.send('node-window:fail', String(message)),
  setMode: (mode, width, height, noteHeight) => ipcRenderer.invoke('node-window:mode', { mode, width, height, noteHeight }),
  retarget: nodeId => ipcRenderer.invoke('node-window:retarget', nodeId),
  toggleFullScreen: () => ipcRenderer.invoke('node-window:toggle-full-screen'),
  beginDrag: () => ipcRenderer.send('node-window:drag-start'),
  moveDrag: () => ipcRenderer.send('node-window:drag-move'),
  endDrag: () => ipcRenderer.send('node-window:drag-end'),
  beginResize: edge => ipcRenderer.send('node-window:resize-start', edge),
  moveResize: () => ipcRenderer.send('node-window:resize-move'),
  endResize: () => ipcRenderer.send('node-window:resize-end'),
  minimize: () => ipcRenderer.send('node-window:minimize'),
  getAlwaysOnTop: () => ipcRenderer.invoke('node-window:get-always-on-top'),
  setAlwaysOnTop: enabled => ipcRenderer.invoke('node-window:set-always-on-top', enabled),
  openInBrowser: () => ipcRenderer.invoke('node-window:open-in-browser'),
  openInWorkspace: sessionId => ipcRenderer.invoke('node-window:open-in-workspace', sessionId),
  copyText: text => ipcRenderer.invoke('node-window:copy-text', text),
  close: () => ipcRenderer.send('node-window:close'),
})
