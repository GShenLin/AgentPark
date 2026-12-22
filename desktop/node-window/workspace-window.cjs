const { app, BrowserWindow, dialog, shell } = require('electron')
const path = require('node:path')
const { appIconPath } = require('./brand.cjs')

// Keep one live workspace per server. Focusing it must not navigate or reload:
// the renderer owns the current conversation, drafts and scroll positions.
const workspaces = new Map()
let quitting = false
app.on('before-quit', () => { quitting = true })
const useCaptionOverlay = process.platform === 'win32'
const captionOverlay = { color: '#00000000', symbolColor: '#302c25', height: 52 }
const revalidatePage = { extraHeaders: 'Cache-Control: no-cache\r\n' }

function foreground(win) {
  if (win.isMinimized()) win.restore()
  win.show()
  win.focus()
}

async function showWorkspace(context, origin, nodeTarget) {
  await context.ready
  const { win } = context
  if (win.isDestroyed()) {
    if (nodeTarget) throw new Error('工作台已关闭。')
    return
  }
  if (nodeTarget) {
    if (new URL(win.webContents.getURL()).origin !== origin) throw new Error('工作台来源已变更。')
    win.webContents.send('workspace-window:open-node', nodeTarget)
  }
  foreground(win)
}

async function openWorkspace(origin, nodeTarget) {
  const existing = workspaces.get(origin)
  if (existing && !existing.win.isDestroyed()) {
    return showWorkspace(existing, origin, nodeTarget)
  }
  const win = new BrowserWindow({
    title: 'AgentPark', icon: appIconPath, width: 1440, height: 960, minWidth: 760, minHeight: 540,
    // On Windows the controls occupy the same row as the web workspace header.
    frame: true, resizable: true, maximizable: true, minimizable: true,
    ...(useCaptionOverlay ? { titleBarStyle: 'hidden', titleBarOverlay: captionOverlay } : {}),
    show: false, autoHideMenuBar: true, backgroundColor: '#edf2f8',
    webPreferences: {
      preload: path.join(__dirname, 'workspace-preload.cjs'),
      partition: `persist:agentpark-workspace-${encodeURIComponent(origin)}`, sandbox: true,
      contextIsolation: true, nodeIntegration: false,
    },
  })
  const context = { win, ready: null }
  workspaces.set(origin, context)
  // Closing the workspace returns it to the tray. Retain the renderer so the
  // selected agent, session, reading position and draft reopen exactly in place.
  win.on('close', event => {
    if (quitting) return
    event.preventDefault()
    win.hide()
  })
  // The web page can label browser tabs with the device name. Keep the native
  // caption used by the Windows taskbar independent of that page title.
  win.on('page-title-updated', event => event.preventDefault())
  const sameOrigin = url => { try { return new URL(url).origin === origin } catch { return false } }
  // Keep workspace window commands scoped to its top-level renderer.
  win.webContents.on('ipc-message', (event, channel, tone) => {
    if (channel !== 'workspace-window:close' && channel !== 'workspace-window:caption-tone') return
    if (event.senderFrame !== win.webContents.mainFrame || !sameOrigin(event.senderFrame.url)) {
      throw new Error('Untrusted workspace window sender.')
    }
    if (channel === 'workspace-window:caption-tone') {
      if (useCaptionOverlay && (tone === 'dark' || tone === 'light')) {
        win.setTitleBarOverlay({ ...captionOverlay, symbolColor: tone === 'dark' ? '#f7f2e9' : '#302c25' })
      }
      return
    }
    if (win.isFocused()) win.close()
  })
  const report = error => { console.error('Workspace window:', error); dialog.showErrorBox('AgentPark', error.message) }
  const external = url => {
    if (/^https?:\/\//.test(url)) void shell.openExternal(url).catch(report)
  }
  win.webContents.on('will-navigate', (event, url) => {
    if (!sameOrigin(url)) { event.preventDefault(); external(url) }
  })
  win.webContents.on('will-attach-webview', event => event.preventDefault())
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (sameOrigin(url) && /^\/peer-board\/[a-f0-9]{64}$/.test(new URL(url).pathname)) {
      // No local workspace preload or IPC bridge in a remote Board.
      const board = new BrowserWindow({
        title: 'AgentPark', icon: appIconPath, width: 1440, height: 960, minWidth: 780, minHeight: 540,
        autoHideMenuBar: true, webPreferences: { sandbox: true, contextIsolation: true, nodeIntegration: false,
          partition: `agentpark-peer-${encodeURIComponent(url)}` },
      })
      board.webContents.on('will-navigate', (event, target) => {
        if (target !== url) { event.preventDefault(); external(target) }
      })
      board.webContents.setWindowOpenHandler(({ url: target }) => { external(target); return { action: 'deny' } })
      board.loadURL(url, revalidatePage).catch(error => { board.destroy(); report(error) })
    } else external(url)
    return { action: 'deny' }
  })
  win.webContents.session.setPermissionRequestHandler((contents, permission, callback, details) => {
    const workspacePage = contents === win.webContents && sameOrigin(contents.getURL())
      && details.isMainFrame && sameOrigin(details.requestingUrl)
    const microphone = permission === 'media' && details.mediaTypes?.length === 1 && details.mediaTypes[0] === 'audio'
    callback(Boolean(workspacePage && (microphone || permission === 'clipboard-sanitized-write')))
  })
  win.on('closed', () => { if (workspaces.get(origin) === context) workspaces.delete(origin) })
  context.ready = win.loadURL(`${origin}/`, revalidatePage)
  try {
    await showWorkspace(context, origin, nodeTarget)
  } catch (error) {
    // A failed initial load must be discarded rather than retained in the tray.
    if (!win.isDestroyed()) win.destroy()
    throw error
  }
}

function setWorkspaceRestartState(origin, state) {
  const context = workspaces.get(origin)
  if (!context || context.win.isDestroyed()) return
  context.win.webContents.send('workspace-window:restart-state', state)
}

async function refreshWorkspace(origin) {
  const context = workspaces.get(origin)
  if (!context) return
  const { win } = context
  context.ready = context.ready.then(() => {
    if (win.isDestroyed()) return
    const url = win.webContents.getURL()
    if (new URL(url).origin !== origin) throw new Error('工作台来源已变更。')
    return win.loadURL(url, revalidatePage)
  }).catch(error => {
    // Drop the failed window so a later open can create a fresh one.
    if (!win.isDestroyed()) win.destroy()
    throw error
  })
  return context.ready
}

module.exports = { openWorkspace, setWorkspaceRestartState, refreshWorkspace }
