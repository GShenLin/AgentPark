const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const { EventEmitter } = require('node:events')
const { trayIconPath } = require('./brand.cjs')
const tick = () => new Promise(resolve => setImmediate(resolve))

test('the whole tray icon flashes while messages are unread and each right-click refreshes the menu', async () => {
  let tray, unread = 0, current = { recent: [], working: [] }
  const timeouts = new Map(), intervals = new Map()
  const requests = [], urls = [], workspaces = [], refreshes = [], errors = [], exports = { exports: {} }
  const hiddenIcon = Symbol('transparent tray icon')
  class FakeTray extends EventEmitter {
    constructor(icon) { super(); assert.equal(icon, trayIconPath); this.image = icon; tray = this }
    setImage(value) { this.image = value }
    setToolTip(value) { this.tooltip = value }
    popUpContextMenu(menu) { this.menu = menu }
    destroy() { this.destroyed = true }
  }
  const channels = [], states = []
  let disconnected = 0, authenticate, failWorker
  class Channel {
    constructor(target, disconnect) {
      this.disconnect = () => { this.closed = true; disconnect() }
      channels.push(this)
      if (target.token === 'next') this.ready = new Promise(resolve => { authenticate = resolve })
    }
    ready = Promise.resolve()
    request(action, fields) {
      requests.push({ action, fields })
      return Promise.resolve(action === 'snapshot' ? current : action === 'device-chat-unread' ? { unread } : { ok: true, restart_request: 'a'.repeat(32) })
    }
    dispose() { this.closed = true }
  }
  vm.runInNewContext(fs.readFileSync(require.resolve('./tray-host.cjs'), 'utf8'), {
    console: { error() {} }, module: exports, Buffer,
    setTimeout: (fn, delay) => { const id = Symbol(); timeouts.set(id, { fn, delay }); return id },
    clearTimeout: id => timeouts.delete(id),
    setInterval: (fn, delay) => { const id = Symbol(); intervals.set(id, { fn, delay }); return id },
    clearInterval: id => intervals.delete(id),
    require: id => {
      if (id === 'electron') return {
        Tray: FakeTray, Menu: { buildFromTemplate: items => items }, nativeImage: {
          createFromPath: iconPath => ({
            isEmpty: () => false,
            resize: ({ width, height }) => { assert.equal(width, 32); assert.equal(height, 32); return iconPath },
          }),
          createFromBitmap: (buffer, { width, height }) => {
            assert.equal(width, 32)
            assert.equal(height, 32)
            assert.deepEqual(buffer, Buffer.alloc(width * height * 4))
            return hiddenIcon
          },
        },
        dialog: { showErrorBox: (...args) => errors.push(args) }, shell: { openExternal: url => { urls.push(url); return Promise.resolve() } },
      }
      if (id === './tray-channel.cjs') return { TrayChannel: Channel }
      if (id === './tray-menu.cjs') return require(id)
      if (id === './brand.cjs') return require(id)
      if (id === './restart-monitor.cjs') return { monitorFailure: (_id, fail) => {
        failWorker = fail
        return () => { failWorker = undefined }
      } }
      if (id === './workspace-window.cjs') return {
        setWorkspaceRestartState: (_, state) => states.push(state),
        openWorkspace: async origin => { workspaces.push(origin) },
        refreshWorkspace: async origin => { refreshes.push(origin) },
      }
      throw new Error(id)
    },
  })
  const host = exports.exports.startTray({ origin: 'http://127.0.0.1:8788', token: 'test', openWorkspace: true }, () => { disconnected++ })
  await tick()
  assert.deepEqual(workspaces, ['http://127.0.0.1:8788'])
  workspaces.length = 0
  const normalIcon = tray.image
  async function poll() {
    const [[id, entry]] = timeouts
    assert.equal(entry.delay, 1200)
    timeouts.delete(id)
    entry.fn()
    await tick()
  }
  unread = 2
  await poll()
  assert.equal(tray.image, hiddenIcon)
  assert.match(tray.tooltip, /2 条未读设备消息/)
  const [flash] = intervals.values()
  assert.equal(flash.delay, 600)
  flash.fn()
  assert.equal(tray.image, normalIcon)
  flash.fn()
  assert.equal(tray.image, hiddenIcon)
  tray.emit('double-click')
  tray.emit('double-click')
  await tick()
  assert.deepEqual(workspaces, ['http://127.0.0.1:8788', 'http://127.0.0.1:8788'])
  assert.deepEqual(urls, [])
  tray.emit('right-click')
  await tick()
  assert.ok(tray.menu.some(item => item.label === 'Working (0)'))
  const node = { graph_id: 'g', node_id: 'n', name: 'Agent', note: '制作动画', state: 'working', saved_at_ns: 123 }
  current = { recent: [node], working: [node] }
  tray.emit('right-click')
  await tick()
  assert.ok(tray.menu.some(item => item.label === 'Working (1)'))
  assert.match(tray.tooltip, /Working 1 · 2 条未读设备消息/)
  assert.equal(tray.menu.filter(item => item.label === '  Agent  ·  制作动画  ·  g').length, 2)
  current = { recent: [{ ...node, note: '检查动画' }], working: [node] }
  tray.emit('right-click')
  await tick()
  assert.ok(tray.menu.some(item => item.label === '  Agent  ·  检查动画  ·  g'))
  tray.menu.find(item => item.label?.startsWith('New agent')).click()
  tray.menu.find(item => item.label?.startsWith('  Agent')).click()
  tray.menu.find(item => item.label === '退出 AgentPark').click()
  await tick()
  assert.equal(urls[0], 'http://127.0.0.1:8788/?desktop_action=new-node')
  assert.equal(requests.filter(item => item.action === 'snapshot').length, 4)
  const opened = requests.find(item => item.action === 'open-node').fields
  assert.equal(opened.graph_id, 'g')
  assert.equal(opened.node_id, 'n')
  assert.ok(requests.some(item => item.action === 'exit'))
  unread = 0
  await poll()
  assert.equal(tray.image, normalIcon)
  assert.doesNotMatch(tray.tooltip, /未读/)
  assert.equal(intervals.size, 0)
  unread = 1
  await poll()
  assert.equal(intervals.size, 1)
  assert.equal(tray.destroyed, undefined) // Wait for backend shutdown, not just a menu click.
  const restart = tray.menu.find(item => item.label === '重启 AgentPark')
  restart.click()
  restart.click()
  await tick()
  assert.equal(requests.filter(item => item.action === 'restart').length, 1)
  assert.deepEqual(states, ['restarting'])
  channels[0].disconnect()
  assert.equal(disconnected, 0)
  const handoff = host.takeOver({ origin: 'http://127.0.0.1:8788', token: 'next', openWorkspace: true })
  assert.equal(host.token, 'test')
  assert.match(tray.tooltip, /重启中/)
  assert.deepEqual(refreshes, [])
  authenticate()
  await handoff
  assert.equal(host.token, 'next')
  assert.deepEqual(states, ['restarting', 'succeeded'])
  assert.deepEqual(refreshes, ['http://127.0.0.1:8788'])
  assert.match(tray.tooltip, /重启成功/)
  assert.equal(failWorker, undefined)
  assert.equal(workspaces.length, 2)
  assert.equal(tray.destroyed, undefined)
  restart.click()
  await tick()
  const timeout = [...timeouts.values()].find(entry => entry.delay === 300000)
  timeout.fn()
  assert.equal(host.restarting, false)
  assert.equal(disconnected, 0)
  assert.match(errors.pop()[1], /重启超时/)
  assert.deepEqual(states, ['restarting', 'succeeded', 'restarting', 'failed'])
  restart.click()
  await tick()
  failWorker(new Error('build failed'))
  assert.equal(host.restarting, false)
  assert.equal(failWorker, undefined)
  assert.match(errors.pop()[1], /build failed/)
  assert.match(tray.tooltip, /重启失败/)
  tray.emit('right-click')
  await tick()
  assert.match(tray.menu[0].label, /重启失败/)
  channels[1].disconnect()
  assert.equal(disconnected, 1)
  host.dispose()
  assert.equal(tray.destroyed, true)
  assert.equal(timeouts.size + intervals.size, 0)
  assert.deepEqual(errors, [])
})
