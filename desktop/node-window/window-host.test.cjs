const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const { EventEmitter } = require('node:events')

function fixture(files = new Map(), initialSessionId) {
  const handlers = new Map(), created = [], externalUrls = [], copiedTexts = [], workspaceRequests = []
  const cursor = { x: 1000, y: 700 }
  class FakeWindow extends EventEmitter {
    constructor(options) {
      super(); this.options = options; this.rect = { x: options.x ?? 900, y: options.y ?? 600, width: options.width, height: options.height }
      this.webContents = new EventEmitter()
      Object.assign(this.webContents, {
        id: created.length + 1, mainFrame: { url: 'http://127.0.0.1:8788/' },
        send: (channel, value) => { this.messages.push([channel, value]) },
        session: { setPermissionRequestHandler: fn => { this.permission = fn } },
        setWindowOpenHandler: fn => { this.popup = fn }, getURL: () => this.webContents.mainFrame.url,
      })
      this.messages = []; this.shown = 0; this.destroyed = false; created.push(this)
    }
    getBounds() { return { ...this.rect } }
    setBounds(rect) { this.rect = rect }
    setPosition(x, y) { this.rect = { ...this.rect, x, y } }
    loadURL(url, options) { this.url = url; this.loadOptions = options; return Promise.resolve() }
    show() { this.shown++ }
    isVisible() { return this.shown > 0 && !this.hidden }
    focus() { this.focused = true }
    isFocused() { return !!this.focused }
    isMinimized() { return !!this.minimized }
    setFullScreen(enabled) {
      if (enabled) {
        this.windowedRect = this.rect
        this.rect = { x: 0, y: 0, width: 1280, height: 840 }
      } else {
        this.rect = this.windowedRect
        this.windowedRect = null
      }
    }
    isAlwaysOnTop() { return this.pinned ?? this.options.alwaysOnTop }
    setAlwaysOnTop(enabled) { this.pinned = enabled }
    minimize() { this.minimized = true }
    restore() { this.minimized = false }
    isDestroyed() { return this.destroyed }
    close() { this.emit('close'); this.destroyed = true; this.emit('closed') }
  }
  const electron = {
    app: { setPath() {}, setName() {} }, BrowserWindow: FakeWindow,
    clipboard: { writeText: text => copiedTexts.push(text) },
    ipcMain: { on: (name, fn) => handlers.set(name, fn), handle: (name, fn) => handlers.set(name, fn) },
    screen: { getCursorScreenPoint: () => ({ ...cursor }), getDisplayMatching: () => ({ workArea: { x: 0, y: 0, width: 1280, height: 800 } }) },
    shell: { async openExternal(url) { externalUrls.push(url) } },
  }
  const fakeFs = {
    readFileSync: key => {
      if (!files.has(key)) throw Object.assign(new Error('Missing file'), { code: 'ENOENT' })
      return files.get(key)
    },
    mkdirSync() {}, writeFileSync: (key, value) => files.set(key, value),
    renameSync: (from, to) => { files.set(to, files.get(from)); files.delete(from) },
  }
  function loadModule(name) {
    const mod = { exports: {} }
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, name), 'utf8'), {
      module: mod, __dirname, URL, console,
      require: id => id === 'electron' ? electron : id === 'node:fs' ? fakeFs
        : id === './workspace-window.cjs' ? { openWorkspace: async (origin, target) => workspaceRequests.push({ origin, ...target }) }
        : id === './window-layout-store.cjs' ? loadModule(id) : require(id),
    })
    return mod.exports
  }
  const host = loadModule('window-host.cjs')
  const target = { origin: 'http://127.0.0.1:8788', graphId: 'g', nodeId: 'n', receipt: 'a'.repeat(32),
    sessionId: initialSessionId }
  const context = host.openNodeWindow(target)
  const event = { sender: context.win.webContents, senderFrame: context.win.webContents.mainFrame }
  return { ...host, handlers, files, created, context, target, event, cursor, externalUrls, copiedTexts, workspaceRequests, clipboard: electron.clipboard, shell: electron.shell }
}

test('opens the workspace for the trusted node and explicitly selected session', async () => {
  const f = fixture(new Map(), 'default')
  const open = f.handlers.get('node-window:open-in-workspace')
  const sessionId = 'c'.repeat(32)
  await open(f.event, sessionId)
  assert.deepEqual(f.workspaceRequests, [{ origin: f.target.origin, graphId: 'g', nodeId: 'n', sessionId }])
  await assert.rejects(open(f.event, 'bad session'), /Invalid node session/)
  await assert.rejects(open({ ...f.event, senderFrame: {} }, sessionId), /Untrusted/)
  assert.equal(f.workspaceRequests.length, 1)
})

test('new node windows revalidate the entry document in their persistent profile', () => {
  const f = fixture()
  assert.equal(f.context.win.url, `${f.target.origin}/`)
  assert.equal(f.context.win.loadOptions.extraHeaders, 'Cache-Control: no-cache\r\n')
})

test('reports actual node window visibility, including minimize and restore', () => {
  const f = fixture(), win = f.context.win
  const visibility = f.handlers.get('node-window:visibility')
  assert.equal(visibility(f.event), false)
  win.show(); win.emit('show')
  win.minimize(); win.emit('minimize')
  win.restore(); win.emit('restore')
  win.hidden = true; win.emit('hide')
  assert.deepEqual(win.messages, [true, false, true, false].map(value => ['node-window:visibility', value]))
  assert.throws(() => visibility({ ...f.event, senderFrame: {} }), /Untrusted/)
})

test('a completion targets its session in a new or already open window', () => {
  const first = '1'.repeat(32), second = '2'.repeat(32)
  const f = fixture(new Map(), first)
  const readTarget = f.handlers.get('node-window:target')
  readTarget(f.event)
  assert.equal(f.event.returnValue.sessionId, first)
  f.handlers.get('node-window:ready')(f.event)
  f.openNodeWindow({ ...f.target, sessionId: second, receipt: 'b'.repeat(32) })
  assert.equal(f.created.length, 1)
  assert.deepEqual(f.context.win.messages, [['node-window:select-session', second]])
  readTarget(f.event)
  assert.equal(f.event.returnValue.sessionId, second)
})

test('closing and restarting the host preserves node geometry through renderer initialization', () => {
  const f = fixture(), rect = { x: 80, y: 60, width: 680, height: 520 }
  f.handlers.get('node-window:mode')(f.event, { mode: 'card', width: 444, height: 546, noteHeight: 48 })
  f.handlers.get('node-window:ready')(f.event)
  f.context.win.setBounds(rect)
  f.context.win.close()
  const restarted = fixture(f.files)
  assert.deepEqual({ ...restarted.context.win.getBounds() }, rect)
  restarted.handlers.get('node-window:mode')(restarted.event, { mode: 'card', width: 444, height: 546, noteHeight: 48 })
  assert.deepEqual({ ...restarted.context.win.getBounds() }, rect)
  const other = restarted.openNodeWindow({ ...restarted.target, nodeId: 'other' })
  assert.equal(other.win.getBounds().width, 720)
  const otherGraph = restarted.openNodeWindow({ ...restarted.target, graphId: 'other' })
  assert.equal(otherGraph.win.getBounds().width, 720)
})

test('restoration fits disconnected displays and accounts for changed note height only once', () => {
  const f = fixture()
  f.handlers.get('node-window:mode')(f.event, { mode: 'card', width: 444, height: 546, noteHeight: 48 })
  f.handlers.get('node-window:ready')(f.event)
  f.context.win.setBounds({ x: 3000, y: -1000, width: 600, height: 500 })
  f.context.win.close()
  const reopened = f.openNodeWindow(f.target)
  assert.deepEqual({ ...reopened.win.getBounds() }, { x: 680, y: 0, width: 600, height: 500 })
  const event = { sender: reopened.win.webContents, senderFrame: reopened.win.webContents.mainFrame }
  const mode = () => f.handlers.get('node-window:mode')(event, { mode: 'card', width: 444, height: 566, noteHeight: 68 })
  mode(); mode()
  assert.equal(reopened.win.getBounds().height, 520)
})

test('renaming moves the saved layout to the new node identity', () => {
  const f = fixture(), rect = { x: 100, y: 120, width: 600, height: 500 }
  f.handlers.get('node-window:ready')(f.event)
  f.context.win.setBounds(rect)
  f.handlers.get('node-window:retarget')(f.event, 'renamed')
  f.context.win.close()
  const restarted = fixture(f.files)
  assert.equal(restarted.context.win.getBounds().width, 720)
  const renamed = restarted.openNodeWindow({ ...restarted.target, nodeId: 'renamed' })
  assert.deepEqual({ ...renamed.win.getBounds() }, rect)
})

test('edge resize anchors opposite edges, uses screen deltas, and ends on release or blur', () => {
  const f = fixture(), call = (name, edge) => f.handlers.get(`node-window:resize-${name}`)(f.event, edge)
  f.context.win.setBounds({ x: 100, y: 100, width: 500, height: 400 })
  f.context.drag = {}
  call('start', 'nw')
  assert.equal(f.context.drag, null)
  f.cursor.x += 40; f.cursor.y += 20; call('move')
  assert.deepEqual({ ...f.context.win.getBounds() }, { x: 140, y: 120, width: 460, height: 380 })
  f.cursor.x += 400; f.cursor.y += 400; call('move')
  assert.deepEqual({ ...f.context.win.getBounds() }, { x: 360, y: 320, width: 240, height: 180 })
  call('end'); f.cursor.x -= 100; call('move')
  assert.equal(f.context.win.getBounds().width, 240)
  call('start', 'se'); f.context.win.emit('blur'); f.cursor.x += 80; call('move')
  assert.equal(f.context.win.getBounds().width, 240)
  assert.throws(() => call('start', 'invalid'), /Invalid/)
  assert.throws(() => f.handlers.get('node-window:resize-start')({ ...f.event, senderFrame: {} }, 'se'), /Untrusted/)
})

test('new node windows open at a readable size and reuse the last manual size across nodes and host restarts', () => {
  const f = fixture(), call = (name, ...args) => f.handlers.get(`node-window:${name}`)(f.event, ...args)
  assert.deepEqual(f.context.win.getBounds(), { x: 280, y: 80, width: 720, height: 640 })
  call('mode', { mode: 'card', width: 444, height: 498, noteHeight: 0 })
  assert.equal(f.context.win.getBounds().width, 720)
  assert.equal(f.context.win.getBounds().height, 640)
  call('ready')
  call('resize-start', 'se')
  f.cursor.x += 120; f.cursor.y -= 70
  call('resize-move'); call('resize-end')
  const other = f.openNodeWindow({ ...f.target, nodeId: 'other' })
  assert.equal(other.win.getBounds().width, 840)
  assert.equal(other.win.getBounds().height, 570)
  const restarted = fixture(f.files)
  const win = restarted.context.win
  assert.equal(win.getBounds().width, 840)
  assert.equal(win.getBounds().height, 570)
  restarted.handlers.get('node-window:mode')(restarted.event, { mode: 'card', width: 444, height: 600, noteHeight: 48 })
  assert.equal(win.getBounds().height, 570)
  const widget = restarted.openNodeWindow({ ...restarted.target, requestId: 'c'.repeat(32) })
  assert.equal(widget.win.getBounds().width, 500)
  assert.equal(widget.win.getBounds().height, 650)
})

test('opening or clicking a resize handle without resizing leaves the shared preference unset', () => {
  const f = fixture(), call = (name, ...args) => f.handlers.get(`node-window:${name}`)(f.event, ...args)
  call('ready')
  call('resize-start', 'se'); call('resize-end')
  f.context.win.setBounds({ ...f.context.win.getBounds(), width: 610 })
  f.context.win.close()
  const other = f.openNodeWindow({ ...f.target, nodeId: 'other' })
  assert.equal(other.win.getBounds().width, 720)
  assert.equal(fixture(f.files).context.win.getBounds().width, 610)
})

test('native clipboard accepts text only from the registered top-level origin', () => {
  const f = fixture(), copy = f.handlers.get('node-window:copy-text')
  copy(f.event, '中文\n```typescript\nconst value = 1\n```')
  assert.deepEqual(f.copiedTexts, ['中文\n```typescript\nconst value = 1\n```'])
  assert.throws(() => copy(f.event, { text: 'invalid' }), /must be a string/)
  assert.throws(() => copy({ ...f.event, senderFrame: {} }, 'subframe'), /Untrusted/)
  assert.throws(() => copy({ ...f.event, sender: { id: 999 } }, 'unknown'), /Untrusted/)
  f.event.senderFrame.url = 'https://other.example/'
  assert.throws(() => copy(f.event, 'external'), /Untrusted/)
  assert.equal(f.copiedTexts.length, 1)
  f.event.senderFrame.url = `${f.target.origin}/`
  f.clipboard.writeText = () => { throw new Error('Clipboard unavailable') }
  assert.throws(() => copy(f.event, 'failure'), /Clipboard unavailable/)
  f.context.win.close()
  assert.throws(() => copy(f.event, 'closed'), /Untrusted/)
})

test('browser links use the owning window graph and current renamed node, with encoded IDs', async () => {
  const f = fixture(), open = f.handlers.get('node-window:open-in-browser')
  f.context.target.graphId = '画布 / A & B'
  f.handlers.get('node-window:retarget')(f.event, '节点 + #?中文')
  await open(f.event, 'https://untrusted.example/')
  const url = new URL(f.externalUrls[0])
  assert.equal(url.origin, f.target.origin)
  assert.equal(url.pathname, '/')
  assert.equal(url.searchParams.get('graph'), '画布 / A & B')
  assert.equal(url.searchParams.get('node'), '节点 + #?中文')
  assert.equal(f.context.win.isDestroyed(), false)
  await assert.rejects(open({ ...f.event, senderFrame: {} }), /Untrusted/)
  f.shell.openExternal = async () => { throw new Error('Browser unavailable') }
  await assert.rejects(open(f.event), /Browser unavailable/)
})

test('launch acknowledgements wait for renderer readiness and repeated opens reuse one window', () => {
  const f = fixture()
  assert.equal(f.files.size, 0)
  f.openNodeWindow({ ...f.target, receipt: 'b'.repeat(32) })
  assert.equal(f.created.length, 1)
  f.handlers.get('node-window:ready')(f.event)
  assert.equal(f.files.size, 2)
  assert.ok([...f.files.values()].every(value => JSON.parse(value).ok === true))
  assert.equal(f.context.win.options.alwaysOnTop, false)
  assert.equal(f.context.win.options.icon, require('./brand.cjs').appIconPath)
  assert.equal(f.context.win.options.webPreferences.nodeIntegration, false)
  assert.equal(f.context.win.options.webPreferences.sandbox, true)
})

test('pinning is explicit, per-window, reversible and restricted to trusted boolean commands', () => {
  const f = fixture(), set = f.handlers.get('node-window:set-always-on-top'), get = f.handlers.get('node-window:get-always-on-top')
  const other = f.openNodeWindow({ ...f.target, nodeId: 'other' })
  assert.equal(get(f.event), false)
  assert.equal(set(f.event, true), true)
  assert.equal(other.win.isAlwaysOnTop(), false)
  f.openNodeWindow(f.target)
  assert.equal(get(f.event), true)
  assert.equal(set(f.event, false), false)
  f.openNodeWindow(f.target)
  assert.equal(get(f.event), false)
  assert.throws(() => set(f.event, 'true'), /must be a boolean/)
  assert.throws(() => set({ ...f.event, senderFrame: {} }, true), /Untrusted/)
  assert.throws(() => get({ ...f.event, senderFrame: {} }), /Untrusted/)
  set(f.event, true)
  f.context.win.close()
  assert.equal(f.openNodeWindow(f.target).win.isAlwaysOnTop(), false)
})

test('chat expansion fits the display and collapsing restores card bounds', () => {
  const f = fixture(), mode = f.handlers.get('node-window:mode')
  mode(f.event, { mode: 'card', width: 280, height: 300 })
  const compact = { ...f.context.win.rect }
  mode(f.event, { mode: 'conversation', width: 2400, height: 1200 })
  assert.equal(f.context.win.rect.width, 1280)
  assert.equal(f.context.win.rect.height, 800)
  assert.equal(f.context.win.rect.x, 0)
  mode(f.event, { mode: 'card', width: 500, height: 500 })
  assert.deepEqual({ ...f.context.win.rect }, compact)
  assert.throws(() => mode(f.event, { mode: 'invalid', width: 20, height: 20 }))
})

test('minimizing keeps the node alive and reopening restores the same window', () => {
  const f = fixture(), minimize = f.handlers.get('node-window:minimize')
  assert.throws(() => minimize({ ...f.event, senderFrame: {} }))
  const other = f.openNodeWindow({ ...f.target, nodeId: 'other' })
  f.context.drag = { cursor: f.cursor, bounds: f.context.win.getBounds() }
  minimize(f.event)
  assert.equal(f.context.win.isMinimized(), true)
  assert.equal(f.context.win.isDestroyed(), false)
  assert.equal(other.win.isMinimized(), false)
  assert.equal(f.context.drag, null)
  assert.equal(f.windows.size, 2)
  assert.equal(f.openNodeWindow(f.target), f.context)
  assert.equal(f.context.win.isMinimized(), false)
  assert.equal(f.context.win.focused, true)
  assert.equal(f.created.length, 2)
})

test('full screen restores the windowed layout and suspends windowed size changes', () => {
  const f = fixture()
  const call = (name, ...args) => f.handlers.get(`node-window:${name}`)(f.event, ...args)
  const rect = { x: 60, y: 40, width: 480, height: 380 }
  const win = f.context.win
  win.setBounds(rect)
  call('ready')
  call('drag-start')
  assert.equal(call('toggle-full-screen'), true)
  const full = win.getBounds()
  assert.equal(full.height, 840)
  call('target')
  assert.equal(f.event.returnValue.fullScreen, true)
  f.cursor.x += 100
  call('drag-move')
  call('drag-start'); call('drag-move')
  call('resize-start', 'se'); call('resize-move')
  assert.equal(call('mode', { mode: 'card', width: 400, height: 400, noteHeight: 48 }), false)
  assert.equal(f.context.noteHeight, 0)
  assert.deepEqual(win.getBounds(), full)
  assert.equal(call('toggle-full-screen'), false)
  assert.deepEqual(win.getBounds(), rect)
  call('toggle-full-screen')
  win.close()
  assert.deepEqual({ ...fixture(f.files).context.win.getBounds() }, rect)
})

test('independent nodes and graphs coexist, only an identical target reuses its window', () => {
  const f = fixture()
  for (let i = 0; i < 20; i++) f.openNodeWindow({ ...f.target, nodeId: `node-${i}` })
  f.openNodeWindow({ ...f.target, graphId: 'another-graph' })
  assert.equal(f.windows.size, 22)
  f.openNodeWindow(f.target)
  assert.equal(f.windows.size, 22)
  assert.equal(f.context.win.focused, true)
})

test('interaction widgets coexist with their node window and other requests', () => {
  const f = fixture()
  const target = { ...f.target, requestId: 'c'.repeat(32) }
  const widget = f.openNodeWindow(target)
  f.openNodeWindow({ ...target, requestId: 'd'.repeat(32) })
  assert.equal(f.windows.size, 3)
  assert.equal(f.openNodeWindow(target), widget)
  const event = { sender: widget.win.webContents, senderFrame: widget.win.webContents.mainFrame }
  const toggleFullScreen = f.handlers.get('node-window:toggle-full-screen')
  assert.throws(() => toggleFullScreen(event), /Interaction windows/)
  assert.throws(() => toggleFullScreen({ ...f.event, senderFrame: {} }), /Untrusted/)
  f.handlers.get('node-window:target')(event)
  assert.equal(event.returnValue.requestId, target.requestId)
  assert.throws(() => f.handlers.get('node-window:retarget')(event, 'other'), /cannot be changed/)
  const escape = { type: 'keyDown', key: 'Escape', isAutoRepeat: false }
  widget.win.webContents.emit('before-input-event', {
    preventDefault() { assert.fail('Interaction forms must retain their own Escape handling.') },
  }, escape)
  assert.equal(widget.win.isDestroyed(), false)
  widget.win.close()
  assert.equal(f.windows.size, 2)
  assert.equal(f.context.win.isDestroyed(), false)
  f.context.win.focus()
  let prevented = false
  f.context.win.webContents.emit('before-input-event', { preventDefault() { prevented = true } }, escape)
  assert.equal(prevented, true)
  assert.equal(f.context.win.isDestroyed(), true)
  assert.equal(f.windows.size, 1)
})

test('note space grows separately from the card, survives chat mode, and shrinks when removed', () => {
  const f = fixture(), mode = options => f.handlers.get('node-window:mode')(f.event, options)
  mode({ mode: 'card', width: 280, height: 348, noteHeight: 48 })
  f.handlers.get('node-window:ready')(f.event)
  assert.equal(f.context.win.rect.height, 688)
  // A user's resize is retained when the note wraps to another line.
  f.context.win.setBounds({ x: 10, y: 10, width: 320, height: 398 })
  mode({ mode: 'card', width: 280, height: 368, noteHeight: 68 })
  assert.equal(f.context.win.rect.width, 320)
  assert.equal(f.context.win.rect.height, 418)
  mode({ mode: 'conversation', width: 700, height: 600 })
  mode({ mode: 'card', width: 280, height: 388, noteHeight: 88 })
  assert.equal(f.context.win.rect.height, 438)
  mode({ mode: 'card', width: 280, height: 300, noteHeight: 0 })
  assert.equal(f.context.win.rect.height, 350)
  mode({ mode: 'card', width: 280, height: 300, noteHeight: 0 })
  assert.equal(f.context.win.rect.height, 350)
  assert.throws(() => mode({ mode: 'card', width: 280, height: 300, noteHeight: NaN }))
})

test('card dragging keeps its initial size and follows native screen coordinates until release or blur', () => {
  const f = fixture(), call = name => f.handlers.get(`node-window:drag-${name}`)(f.event)
  const win = f.context.win
  const start = { x: 900, y: 600, width: 517, height: 421 }
  win.setBounds(start)
  const { setBounds } = win
  const moves = []
  win.setBounds = rect => {
    moves.push({ ...rect })
    // Simulate native bounds rounding so the next move must reuse the initial size.
    setBounds.call(win, { ...rect, width: rect.width + 1, height: rect.height + 1 })
  }
  call('start')
  f.cursor.x += 40; f.cursor.y -= 20; call('move')
  f.cursor.x += 15; call('move')
  call('end'); f.cursor.x += 100; call('move')
  call('start'); win.emit('blur'); f.cursor.x += 100; call('move')
  assert.deepEqual(moves, [
    { ...start, x: 940, y: 580 },
    { ...start, x: 955, y: 580 },
  ])
})

test('rename updates duplicate detection and preload identity, without exposing IPC to subframes', () => {
  const f = fixture()
  f.handlers.get('node-window:retarget')(f.event, 'renamed')
  f.handlers.get('node-window:target')(f.event)
  assert.equal(f.event.returnValue.nodeId, 'renamed')
  f.openNodeWindow({ ...f.target, nodeId: 'renamed', receipt: 'c'.repeat(32) })
  assert.equal(f.created.length, 1)
  assert.throws(() => f.handlers.get('node-window:close')({ ...f.event, senderFrame: {} }))
  f.context.win.close()
  assert.equal(f.windows.size, 0)
})

test('external navigation and non-audio permissions cannot gain desktop access', () => {
  const f = fixture()
  let prevented = false
  f.context.win.webContents.emit('will-navigate', { preventDefault: () => { prevented = true } }, 'https://other.example')
  assert.equal(prevented, true)
  let allowed
  f.context.win.permission(f.context.win.webContents, 'media', value => { allowed = value }, { mediaTypes: ['video'] })
  assert.equal(allowed, false)
  f.context.win.permission(f.context.win.webContents, 'media', value => { allowed = value }, { mediaTypes: ['audio'] })
  assert.equal(allowed, true)
})

test('image clipboard writes belong only to the registered node main page', () => {
  const f = fixture(), contents = f.context.win.webContents
  const page = { isMainFrame: true, requestingUrl: f.target.origin + '/' }
  function request(sender, permission, details) {
    let allowed
    f.context.win.permission(sender, permission, value => { allowed = value }, details)
    return allowed
  }
  assert.equal(request(contents, 'clipboard-sanitized-write', page), true)
  assert.equal(request(contents, 'clipboard-read', page), false)
  assert.equal(request(contents, 'clipboard-sanitized-write', { ...page, isMainFrame: false }), false)
  assert.equal(request(contents, 'clipboard-sanitized-write', { ...page, requestingUrl: 'https://other.example' }), false)
  assert.equal(request({ id: 999 }, 'clipboard-sanitized-write', page), false)
  contents.mainFrame.url = 'https://other.example'
  assert.equal(request(contents, 'clipboard-sanitized-write', page), false)
})

test('a previously ready window cannot acknowledge success after reload failure', () => {
  const f = fixture()
  f.handlers.get('node-window:ready')(f.event)
  f.context.win.webContents.emit('did-start-loading')
  f.openNodeWindow({ ...f.target, receipt: 'b'.repeat(32) })
  assert.equal(f.files.size, 1)
  f.handlers.get('node-window:fail')(f.event, 'Bootstrap unavailable')
  f.openNodeWindow({ ...f.target, receipt: 'c'.repeat(32) })
  const results = [...f.files.values()].map(value => JSON.parse(value))
  assert.equal(results.length, 3)
  assert.equal(results[1].ok, false)
  assert.equal(results[2].error, 'Bootstrap unavailable')
})
