const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const { EventEmitter } = require('node:events')

function fixture(load = () => Promise.resolve()) {
  const created = [], urls = [], errors = [], mod = { exports: {} }
  const app = new EventEmitter()
  class Window extends EventEmitter {
    constructor(options) {
      super(); this.options = options; this.loads = []; this.shows = 0; this.focuses = 0; this.messages = []; this.overlays = []; this.visible = false
      this.webContents = new EventEmitter()
      Object.assign(this.webContents, {
        mainFrame: { url: 'http://127.0.0.1:8788/' },
        getURL: () => this.url,
        send: (channel, value) => this.messages.push([channel, value]),
        setWindowOpenHandler: handler => { this.popup = handler },
        session: { setPermissionRequestHandler: handler => { this.permission = handler } },
      })
      created.push(this)
    }
    loadURL(url, options) { this.url = url; this.loads.push({ url, options }); return load() }
    isDestroyed() { return !!this.destroyed }
    isMinimized() { return !!this.minimized }
    restore() { this.minimized = false }
    show() { this.shows++; this.visible = true }
    hide() { this.visible = false }
    focus() { this.focuses++ }
    isFocused() { return this.visible && this.focuses > 0 && !this.minimized }
    close() {
      let prevented = false
      this.emit('close', { preventDefault() { prevented = true } })
      if (!prevented) this.destroy()
    }
    destroy() { this.destroyed = true; this.visible = false; this.emit('closed') }
    setTitleBarOverlay(options) { this.overlays.push(options) }
  }
  const dialog = { showErrorBox: (...args) => errors.push(args), showMessageBox: async () => ({ response: 1 }) }
  vm.runInNewContext(fs.readFileSync(require.resolve('./workspace-window.cjs'), 'utf8'), {
    module: mod, __dirname, URL, console, process: { platform: 'win32' },
    require: id => id === 'electron'
      ? { app, BrowserWindow: Window, dialog, shell: { openExternal: async url => { urls.push(url) } } }
      : require(id),
  })
  return { open: mod.exports.openWorkspace, refresh: mod.exports.refreshWorkspace, created, urls, errors, dialog, app }
}
const origin = 'http://127.0.0.1:8788'

test('opens a local peer route in its own isolated workspace, leaving the main window in place', async () => {
  const f = fixture()
  await f.open(origin)
  const url = origin + '/peer-board/' + 'a'.repeat(64)
  const main = f.created[0]
  assert.equal(main.popup({ url }).action, 'deny')
  assert.equal(f.created[1].url, url)
  assert.equal(f.created[1].options.webPreferences.preload, undefined)
  assert.equal(main.url, origin + '/')
  assert.deepEqual(f.urls, [])
  main.popup({ url: url.replace(origin, 'https://other.example') })
  assert.equal(f.created.length, 2)
  assert.equal(f.urls.length, 1)
})

test('refreshes the existing workspace against a restarted server without reopening a hidden window', async () => {
  let finishReload, loading = false
  const f = fixture(() => loading ? new Promise(resolve => { finishReload = resolve }) : Promise.resolve())
  await f.refresh(origin)
  await f.open(origin)
  const win = f.created[0]
  win.close()
  await f.refresh('http://127.0.0.1:8888')
  assert.equal(win.loads.length, 1)
  loading = true
  const refreshing = f.refresh(origin)
  const node = { graphId: 'g', nodeId: 'n', sessionId: 's' }
  const opening = f.open(origin, node)
  await Promise.resolve()
  assert.equal(f.created.length, 1)
  assert.equal(win.loads.length, 2)
  assert.equal(win.loads[1].url, `${origin}/`)
  assert.equal(win.loads[1].options.extraHeaders, 'Cache-Control: no-cache\r\n')
  assert.equal(win.visible, false)
  assert.deepEqual(win.messages, [])
  finishReload()
  await Promise.all([refreshing, opening])
  assert.equal(win.loads.length, 2)
  assert.deepEqual(win.messages, [['workspace-window:open-node', node]])
})

test('keeps the native workspace title when the page names the device', async () => {
  const f = fixture()
  await f.open(origin)
  const win = f.created[0]
  assert.equal(win.options.title, 'AgentPark')
  assert.equal(win.options.icon, require('./brand.cjs').appIconPath)
  assert.equal(win.options.titleBarStyle, 'hidden')
  assert.equal(win.options.titleBarOverlay.height, 52)
  let prevented = false
  win.emit('page-title-updated', { preventDefault() { prevented = true } }, 'My device', true)
  assert.equal(prevented, true)
})

test('workspace caption switches contrast for the theme only from the trusted page', async () => {
  const f = fixture()
  await f.open(origin)
  const win = f.created[0]
  const send = (senderFrame, tone) => win.webContents.emit('ipc-message', { senderFrame }, 'workspace-window:caption-tone', tone)
  assert.throws(() => send({ url: origin }, 'dark'), /Untrusted/)
  const frame = win.webContents.mainFrame
  send(frame, 'arbitrary')
  assert.equal(win.overlays.length, 0)
  send(frame, 'dark')
  send(frame, 'light')
  assert.deepEqual(win.overlays.map(overlay => overlay.symbolColor), ['#f7f2e9', '#302c25'])
})

test('repeated opens restore and focus the same workspace without navigating away from drafts', async () => {
  const f = fixture()
  await f.open(origin)
  const win = f.created[0]
  win.url = `${origin}/?graph=g&node=employee`
  win.minimized = true
  await f.open(origin)
  await f.open(origin)
  assert.equal(f.created.length, 1)
  assert.equal(win.loads.length, 1)
  assert.equal(win.url, `${origin}/?graph=g&node=employee`)
  assert.equal(win.minimized, false)
  assert.equal(win.focuses, 3)
  assert.deepEqual(f.urls, [])
  assert.equal(win.options.webPreferences.sandbox, true)
  assert.equal(win.options.webPreferences.nodeIntegration, false)
  assert.equal(win.options.frame, true)
  assert.equal(win.options.resizable, true)
  assert.equal(win.options.maximizable, true)
  assert.equal(win.options.minimizable, true)
})

test('rapid double clicks during loading share a single window', async () => {
  let finish
  const f = fixture(() => new Promise(resolve => { finish = resolve }))
  const first = f.open(origin), second = f.open(origin)
  assert.equal(f.created.length, 1)
  finish()
  await Promise.all([first, second])
  assert.equal(f.created[0].loads.length, 1)
})

test('passes the selected conversation to new and existing workspaces without reloading', async () => {
  const f = fixture()
  const first = { graphId: 'company', nodeId: 'CEO', sessionId: 'a'.repeat(32) }
  const second = { ...first, sessionId: 'b'.repeat(32) }
  await f.open(origin, first)
  const win = f.created[0]
  win.minimized = true
  await f.open(origin, second)
  assert.equal(f.created.length, 1)
  assert.equal(win.loads.length, 1)
  assert.equal(win.minimized, false)
  assert.deepEqual(win.messages, [['workspace-window:open-node', first], ['workspace-window:open-node', second]])
})

test('native Escape reaches the page; only a trusted renderer can hide its focused workspace', async () => {
  const f = fixture()
  await f.open(origin)
  await f.open('http://127.0.0.1:8888')
  const win = f.created[0]
  let prevented = 0
  const event = { preventDefault() { prevented++ } }
  const escape = { type: 'keyDown', key: 'Escape', isAutoRepeat: false }
  win.minimized = true
  win.webContents.emit('before-input-event', event, escape)
  win.minimized = false
  win.webContents.emit('before-input-event', event, { ...escape, isAutoRepeat: true })
  win.webContents.emit('before-input-event', event, { ...escape, type: 'keyUp' })
  win.webContents.emit('before-input-event', event, { ...escape, key: 'Enter' })
  assert.equal(win.isDestroyed(), false)
  assert.equal(prevented, 0)
  win.webContents.emit('before-input-event', event, escape)
  assert.equal(win.isDestroyed(), false)
  assert.equal(prevented, 0)
  const close = senderFrame => win.webContents.emit('ipc-message', { senderFrame }, 'workspace-window:close')
  assert.throws(() => close({ url: origin }), /Untrusted/)
  const frame = win.webContents.mainFrame
  frame.url = 'https://other.example/'
  assert.throws(() => close(frame), /Untrusted/)
  frame.url = `${origin}/`
  win.minimized = true
  close(frame)
  assert.equal(win.isDestroyed(), false)
  win.minimized = false
  win.url = `${origin}/?graph=company&node=CEO`
  const readingState = { sessionId: 'a'.repeat(32), scrollTop: 4300, draft: 'unfinished message' }
  win.readingState = readingState
  close(frame)
  assert.equal(win.isDestroyed(), false)
  assert.equal(win.visible, false)
  assert.equal(f.created[1].isDestroyed(), false)
  await f.open(origin)
  assert.equal(f.created.length, 2)
  assert.equal(win.visible, true)
  assert.equal(win.loads.length, 1)
  assert.equal(win.url, `${origin}/?graph=company&node=CEO`)
  assert.equal(win.readingState, readingState)
  assert.deepEqual(win.messages, [])
  assert.notEqual(f.created[0].options.webPreferences.partition, f.created[1].options.webPreferences.partition)
})

test('caption close retains the workspace and repeated tray opens reuse it', async () => {
  const f = fixture()
  await f.open(origin)
  const win = f.created[0]
  for (let i = 0; i < 3; i++) {
    win.close()
    assert.equal(win.isDestroyed(), false)
    assert.equal(win.visible, false)
    await f.open(origin)
    assert.equal(win.visible, true)
  }
  assert.equal(f.created.length, 1)
  assert.equal(win.loads.length, 1)
})

test('an explicit conversation request opens in the retained workspace after closing', async () => {
  const f = fixture()
  await f.open(origin)
  const win = f.created[0]
  win.close()
  const target = { graphId: 'company', nodeId: 'CEO', sessionId: 'a'.repeat(32) }
  await f.open(origin, target)
  assert.equal(win.visible, true)
  assert.equal(f.created.length, 1)
  assert.equal(win.loads.length, 1)
  assert.deepEqual(win.messages, [['workspace-window:open-node', target]])
})

test('application exit destroys visible and retained workspaces', async () => {
  const f = fixture()
  await f.open(origin)
  await f.open('http://127.0.0.1:8888')
  f.created[0].close()
  assert.equal(f.created[0].visible, false)
  f.app.emit('before-quit')
  for (const win of f.created) {
    win.close()
    assert.equal(win.isDestroyed(), true)
  }
})

test('only the workspace main page can write to the clipboard', async () => {
  const f = fixture()
  await f.open(origin)
  const win = f.created[0]
  const page = { isMainFrame: true, requestingUrl: `${origin}/?graph=default` }
  const request = async (contents, permission, details) => {
    let allowed
    await win.permission(contents, permission, value => { allowed = value }, details)
    return allowed
  }
  const write = 'clipboard-sanitized-write'
  assert.equal(await request(win.webContents, write, page), true)
  assert.equal(await request(win.webContents, 'clipboard-read', page), false)
  assert.equal(await request(win.webContents, write, { ...page, isMainFrame: false }), false)
  assert.equal(await request(win.webContents, write, { ...page, requestingUrl: 'https://other.example/' }), false)
  assert.equal(await request({ getURL: () => origin }, write, page), false)
  win.url = 'https://other.example/'
  assert.equal(await request(win.webContents, write, page), false)
})

test('load failures propagate and leave no stale window blocking a retry', async () => {
  let fail = true
  const f = fixture(() => fail ? Promise.reject(new Error('Service unavailable')) : Promise.resolve())
  await assert.rejects(f.open(origin), /Service unavailable/)
  assert.equal(f.created[0].destroyed, true)
  fail = false
  await f.open(origin)
  assert.equal(f.created.length, 2)
  assert.equal(f.created[1].focuses, 1)
})

test('external navigation cannot replace the workspace or obtain desktop privileges', async () => {
  const f = fixture()
  await f.open(origin)
  const win = f.created[0]
  let prevented = false, allowed
  win.webContents.emit('will-navigate', { preventDefault() { prevented = true } }, 'https://example.com/')
  assert.equal(prevented, true)
  assert.deepEqual(f.urls, ['https://example.com/'])
  assert.equal(win.popup({ url: 'file:///secret' }).action, 'deny')
  await win.permission(win.webContents, 'media', value => { allowed = value }, { mediaTypes: ['video'] })
  assert.equal(allowed, false)
  await win.permission(win.webContents, 'media', value => { allowed = value }, { mediaTypes: ['audio'] })
  assert.equal(allowed, false)
  const mainPage = { isMainFrame: true, requestingUrl: origin, mediaTypes: ['audio'] }
  f.dialog.showMessageBox = () => assert.fail('Starting a call must not prompt again')
  await win.permission(win.webContents, 'media', value => { allowed = value }, mainPage)
  assert.equal(allowed, true)
  for (const denied of [{ isMainFrame: false }, { requestingUrl: 'https://other.example/' },
    { mediaTypes: ['video'] }, { mediaTypes: ['audio', 'video'] }, { mediaTypes: [] }]) {
    await win.permission(win.webContents, 'media', value => { allowed = value }, { ...mainPage, ...denied })
    assert.equal(allowed, false)
  }
})
