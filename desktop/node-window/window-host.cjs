const { app, BrowserWindow, clipboard, ipcMain, screen, shell } = require('electron')
const fs = require('node:fs')
const path = require('node:path')
const { ROOT, windowKey, receiptPath } = require('./contract.cjs')
const { RESIZE_EDGES, fitBounds, resizeBounds } = require('./window-geometry.cjs')
const { WindowLayoutStore } = require('./window-layout-store.cjs')
const { bindEscapeToClose } = require('./window-shortcuts.cjs')
const { openWorkspace } = require('./workspace-window.cjs')
const { appIconPath } = require('./brand.cjs')

// Separate from the browser profile. Windows survive the page that launched them.
app.setPath('userData', path.join(ROOT, '.runtime/node-window-profile'))
const windows = new Map()
const contexts = new Map()
const layouts = new WindowLayoutStore(path.join(ROOT, '.runtime/node-window-profile/window-layouts.json'))
const DEFAULT_NODE_WINDOW_SIZE = { width: 720, height: 640 }

function rememberLayout(context, previousKey, preferredSize) {
  if (context.target.requestId || !context.ready) return
  layouts.save(windowKey(context.target), {
    bounds: { ...context.bounds, [context.mode]: context.fullScreenBounds ?? context.win.getBounds() },
    noteHeight: context.noteHeight ?? 0,
  }, previousKey, preferredSize)
}

function completeResize(context) {
  const session = context.resize
  context.resize = null
  if (!session?.moved || context.target.requestId || context.fullScreenBounds || context.mode !== 'card') return
  const { width, height } = context.win.getBounds()
  if (width !== session.bounds.width || height !== session.bounds.height) return { width, height }
}

function finishResize(context) {
  const preferredSize = completeResize(context)
  if (preferredSize) rememberLayout(context, undefined, preferredSize)
}

function initialNodeBounds(saved, preferredSize, minimum) {
  const placement = saved?.bounds.card
  const display = screen.getDisplayMatching(placement ?? { ...screen.getCursorScreenPoint(), width: 1, height: 1 })
  const area = display.workArea
  const { width, height } = preferredSize ?? placement ?? DEFAULT_NODE_WINDOW_SIZE
  return fitBounds({
    x: placement?.x ?? area.x + (area.width - width) / 2,
    y: placement?.y ?? area.y + (area.height - height) / 2,
    width, height,
  }, area, minimum)
}

function acknowledge(context, result) {
  for (const id of context.receipts.splice(0)) {
    const dest = receiptPath(id)
    fs.mkdirSync(path.dirname(dest), { recursive: true })
    fs.writeFileSync(`${dest}.tmp`, JSON.stringify(result))
    fs.renameSync(`${dest}.tmp`, dest)
  }
}

function isWindowVisible(win) {
  return win.isVisible() && !win.isMinimized()
}

function resize(context, { mode, width, height, noteHeight }) {
  if (!['card', 'conversation'].includes(mode) || !Number.isFinite(width) || !Number.isFinite(height)) throw new Error('Invalid window dimensions.')
  if (noteHeight !== undefined && (mode !== 'card' || !Number.isFinite(noteHeight) || noteHeight < 0 || noteHeight > 248)) throw new Error('Invalid note height.')
  if (context.fullScreenBounds) return false
  const win = context.win
  const current = win.getBounds()
  const sameMode = context.mode === mode
  if (context.mode !== mode) {
    context.bounds[context.mode] = current
    context.mode = mode
  }
  let desired = context.bounds[mode]
  if (noteHeight !== undefined) {
    // Notes occupy their own space. Preserve manually resized card dimensions,
    // including when a note changed while the conversation was expanded.
    const delta = !context.ready && context.usesPreferredSize ? 0 : noteHeight - context.noteHeight
    if (sameMode) desired = current
    if (desired) desired = { ...desired, height: desired.height + delta }
    context.noteHeight = noteHeight
    if (context.bounds.card && desired) context.bounds.card = desired
  }
  const area = screen.getDisplayMatching(current).workArea
  const next = fitBounds(desired ?? { ...current, width, height }, area, context.minimum)
  if (next.x !== current.x || next.y !== current.y || next.width !== current.width || next.height !== current.height) win.setBounds(next)
  return true
}

function openNodeWindow(target) {
  const key = windowKey(target)
  const existing = windows.get(key)
  if (existing && !existing.win.isDestroyed()) {
    if (target.sessionId) {
      existing.target = { ...existing.target, sessionId: target.sessionId }
      existing.win.webContents.send('node-window:select-session', target.sessionId)
    }
    existing.receipts.push(target.receipt)
    if (existing.failure) acknowledge(existing, { ok: false, error: existing.failure })
    else if (existing.ready) acknowledge(existing, { ok: true })
    if (existing.win.isMinimized()) existing.win.restore()
    existing.win.show(); existing.win.focus()
    return existing
  }
  const saved = target.requestId ? undefined : layouts.get(key)
  const preferredSize = target.requestId ? undefined : layouts.getPreferredSize()
  const minimum = { width: target.requestId ? 340 : 240, height: target.requestId ? 280 : 180 }
  const initialBounds = target.requestId ? { width: 500, height: 650 } : initialNodeBounds(saved, preferredSize, minimum)
  const win = new BrowserWindow({
    minWidth: minimum.width, minHeight: minimum.height,
    ...initialBounds,
    title: 'AgentPark · 小 Agent', icon: appIconPath, show: false, frame: false, transparent: true,
    // Node cards resize through their visible-edge handles and setBounds.
    // Native resizing adds a second hit region around the transparent margins.
    // Interaction forms do not have custom handles and still use native resizing.
    alwaysOnTop: !!target.requestId, resizable: !!target.requestId, backgroundColor: '#00000000',
    webPreferences: {
      preload: path.join(__dirname, 'preload.cjs'), sandbox: true,
      contextIsolation: true, nodeIntegration: false, backgroundThrottling: false,
    },
  })
  const context = { win, target, minimum, mode: 'card', bounds: saved?.bounds ?? {}, noteHeight: saved?.noteHeight ?? 0, usesPreferredSize: !!preferredSize,
    receipts: [target.receipt], ready: false, failure: '' }
  win.on('blur', () => { context.drag = null; finishResize(context) })
  for (const event of ['show', 'hide', 'minimize', 'restore']) {
    win.on(event, () => win.webContents.send('node-window:visibility', isWindowVisible(win)))
  }
  win.on('close', () => rememberLayout(context, undefined, completeResize(context)))
  if (!target.requestId) bindEscapeToClose(win)
  windows.set(key, context); contexts.set(win.webContents.id, context)
  const fail = error => { context.ready = false; context.failure = error; acknowledge(context, { ok: false, error }) }
  win.webContents.on('did-start-loading', () => { context.ready = false; context.failure = '' })
  const trusted = url => { try { return new URL(url).origin === target.origin } catch { return false } }
  win.webContents.on('will-navigate', (event, url) => { if (!trusted(url)) event.preventDefault() })
  win.webContents.on('will-attach-webview', event => event.preventDefault())
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:\/\//.test(url)) void shell.openExternal(url)
    return { action: 'deny' }
  })
  win.webContents.session.setPermissionRequestHandler((contents, permission, callback, details) => {
    const owner = contexts.get(contents?.id)
    const trustedPage = !!owner && new URL(contents.getURL()).origin === owner.target.origin
    const microphone = permission === 'media' && !!details.mediaTypes?.length && details.mediaTypes.every(type => type === 'audio')
    let clipboardWrite = false
    if (trustedPage && permission === 'clipboard-sanitized-write' && details.isMainFrame) {
      try { clipboardWrite = new URL(details.requestingUrl).origin === owner.target.origin } catch { clipboardWrite = false }
    }
    callback(Boolean(trustedPage && (microphone || clipboardWrite)))
  })
  win.webContents.on('render-process-gone', (_event, detail) => {
    console.error('Node renderer exited', detail.reason)
    fail(`Node renderer exited: ${detail.reason}`)
  })
  win.on('closed', () => {
    acknowledge(context, { ok: false, error: 'Node window closed before readiness.' })
    windows.delete(windowKey(context.target))
    for (const [id, value] of contexts) if (value === context) contexts.delete(id)
  })
  // The profile outlives server deployments. Revalidate the HTML entry point so
  // new windows cannot restore a cached page that references an older UI bundle.
  win.loadURL(`${target.origin}/`, { extraHeaders: 'Cache-Control: no-cache\r\n' }).catch(error => {
    console.error(error)
    fail(error.message)
    win.show()
  })
  // Bootstrap failures remain visible and explainable rather than a hidden process.
  win.once('ready-to-show', () => win.show())
  return context
}

function senderContext(event) {
  const context = contexts.get(event.sender.id)
  if (!context || event.senderFrame !== event.sender.mainFrame || new URL(event.senderFrame.url).origin !== context.target.origin) throw new Error('Untrusted node window sender.')
  return context
}
ipcMain.on('node-window:ready', event => {
  const context = senderContext(event)
  context.ready = true; acknowledge(context, { ok: true }); context.win.show()
})
ipcMain.on('node-window:target', event => {
  const context = contexts.get(event.sender.id)
  if (!context || event.senderFrame !== event.sender.mainFrame) { event.returnValue = null; return }
  event.returnValue = { graphId: context.target.graphId, nodeId: context.target.nodeId,
    ...(context.fullScreenBounds ? { fullScreen: true } : {}),
    ...(context.target.sessionId ? { sessionId: context.target.sessionId } : {}),
    ...(context.target.requestId ? { requestId: context.target.requestId } : {}) }
})
ipcMain.handle('node-window:visibility', event => isWindowVisible(senderContext(event).win))
ipcMain.handle('node-window:retarget', (event, nodeId) => {
  const context = senderContext(event)
  if (context.target.requestId) throw new Error('Interaction window identity cannot be changed.')
  if (typeof nodeId !== 'string' || !nodeId.trim()) throw new Error('Invalid node identity.')
  const next = { ...context.target, nodeId }
  const existing = windows.get(windowKey(next))
  if (existing && existing !== context) throw new Error('A window for this node already exists.')
  const previousKey = windowKey(context.target)
  const previousTarget = context.target
  context.target = next
  try { rememberLayout(context, previousKey) }
  catch (error) { context.target = previousTarget; throw error }
  windows.delete(previousKey)
  windows.set(windowKey(next), context)
})
ipcMain.on('node-window:fail', (event, error) => {
  const context = senderContext(event)
  context.ready = false; context.failure = String(error)
  acknowledge(context, { ok: false, error: context.failure })
})
ipcMain.handle('node-window:mode', (event, options) => resize(senderContext(event), options))
ipcMain.handle('node-window:get-always-on-top', event => senderContext(event).win.isAlwaysOnTop())
ipcMain.handle('node-window:set-always-on-top', (event, enabled) => {
  const { win } = senderContext(event)
  if (typeof enabled !== 'boolean') throw new TypeError('Always-on-top state must be a boolean.')
  win.setAlwaysOnTop(enabled)
  return win.isAlwaysOnTop()
})
ipcMain.handle('node-window:copy-text', (event, text) => {
  senderContext(event)
  if (typeof text !== 'string') throw new TypeError('Clipboard text must be a string.')
  clipboard.writeText(text)
})
ipcMain.handle('node-window:open-in-browser', async event => {
  const { target } = senderContext(event)
  const url = new URL('/', target.origin)
  url.searchParams.set('graph', target.graphId)
  url.searchParams.set('node', target.nodeId)
  await shell.openExternal(url.href)
})
ipcMain.handle('node-window:open-in-workspace', async (event, sessionId) => {
  const { target } = senderContext(event)
  if (target.requestId) throw new Error('Interaction windows have no workspace conversation.')
  if (sessionId !== undefined && (typeof sessionId !== 'string' || !/^(default|[a-f0-9]{32})$/.test(sessionId))) {
    throw new Error('Invalid node session target.')
  }
  await openWorkspace(target.origin, { graphId: target.graphId, nodeId: target.nodeId, sessionId })
})
ipcMain.on('node-window:close', event => senderContext(event).win.close())
ipcMain.handle('node-window:toggle-full-screen', event => {
  const context = senderContext(event)
  if (context.target.requestId) throw new Error('Interaction windows cannot toggle full screen.')
  const { win } = context
  context.drag = null
  finishResize(context)
  if (context.fullScreenBounds) {
    win.setFullScreen(false)
    context.fullScreenBounds = null
    return false
  }
  // Electron can report the full-screen rectangle as the normal bounds on Windows.
  context.fullScreenBounds = win.getBounds()
  win.setFullScreen(true)
  return true
})
ipcMain.on('node-window:minimize', event => {
  const context = senderContext(event)
  context.drag = null
  finishResize(context)
  context.win.minimize()
})
ipcMain.on('node-window:drag-start', event => {
  const context = senderContext(event)
  if (context.fullScreenBounds) return
  finishResize(context)
  if (context.mode === 'card') context.drag = { cursor: screen.getCursorScreenPoint(), bounds: context.win.getBounds() }
})
ipcMain.on('node-window:drag-move', event => {
  const context = senderContext(event), drag = context.drag
  if (!drag) return
  const cursor = screen.getCursorScreenPoint()
  // Reusing Electron's current size on every move compounds DPI rounding on Windows.
  context.win.setBounds({
    ...drag.bounds,
    x: drag.bounds.x + cursor.x - drag.cursor.x,
    y: drag.bounds.y + cursor.y - drag.cursor.y,
  })
})
ipcMain.on('node-window:drag-end', event => { senderContext(event).drag = null })

ipcMain.on('node-window:resize-start', (event, edge) => {
  const context = senderContext(event)
  if (!RESIZE_EDGES.has(edge)) throw new Error('Invalid window resize edge.')
  if (context.fullScreenBounds) return
  finishResize(context)
  context.drag = null
  context.resize = { edge, cursor: screen.getCursorScreenPoint(), bounds: context.win.getBounds(), moved: false }
})
ipcMain.on('node-window:resize-move', event => {
  const context = senderContext(event), session = context.resize
  if (!session) return
  const cursor = screen.getCursorScreenPoint()
  const bounds = resizeBounds(session.bounds, session.edge,
    { x: cursor.x - session.cursor.x, y: cursor.y - session.cursor.y }, context.minimum)
  session.moved ||= bounds.width !== session.bounds.width || bounds.height !== session.bounds.height
  context.win.setBounds(bounds)
})
ipcMain.on('node-window:resize-end', event => { finishResize(senderContext(event)) })

module.exports = { openNodeWindow, windows }
