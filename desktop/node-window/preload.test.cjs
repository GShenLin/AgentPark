const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')

test('workspace preload buffers a conversation request until the renderer subscribes', () => {
  let bridge
  const calls = []
  const handlers = new Map()
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, 'workspace-preload.cjs'), 'utf8'), {
    process: { platform: 'win32' },
    require: id => {
      assert.equal(id, 'electron')
      return {
        contextBridge: { exposeInMainWorld(name, value) {
          assert.equal(name, 'agentParkWorkspaceWindow'); bridge = value
        } },
        ipcRenderer: { send: (...args) => calls.push(args), on: (name, handler) => handlers.set(name, handler) },
      }
    },
  })
  assert.deepEqual(Object.keys(bridge), ['close', 'setCaptionTone', 'onRestartChanged', 'onNodeRequested'])
  const states = []
  handlers.get('workspace-window:restart-state')({}, 'restarting')
  const stop = bridge.onRestartChanged(state => states.push(state))
  handlers.get('workspace-window:restart-state')({}, 'succeeded')
  stop()
  handlers.get('workspace-window:restart-state')({}, 'restarting')
  assert.deepEqual(states, ['restarting', 'succeeded'])
  bridge.close('ignored')
  bridge.setCaptionTone('dark')
  assert.deepEqual(calls, [['workspace-window:close'], ['workspace-window:caption-tone', 'dark']])
  const first = { graphId: 'g', nodeId: 'n', sessionId: 'default' }
  const second = { ...first, sessionId: 'a'.repeat(32) }
  const deliver = target => handlers.get('workspace-window:open-node')({}, target)
  const seen = []
  deliver(first)
  const unsubscribe = bridge.onNodeRequested(target => seen.push(target))
  deliver(second)
  unsubscribe()
  assert.deepEqual(seen, [first, second])
  bridge.onNodeRequested(target => seen.push(target))()
  assert.deepEqual(seen, [first, second])
})

test('preload exposes an awaited text-copy bridge without exposing generic IPC', async () => {
  let bridge
  const calls = [], failure = new Error('Clipboard unavailable')
  const handlers = new Map()
  let reject = false
  const electron = {
    contextBridge: { exposeInMainWorld(name, value) {
      assert.equal(name, 'agentParkNodeWindow')
      bridge = value
    } },
    ipcRenderer: {
      send: (...args) => calls.push(args),
      sendSync: () => ({ graphId: 'g', nodeId: 'n', sessionId: 'default' }),
      on: (name, handler) => handlers.set(name, handler),
      removeListener: (name, handler) => { if (handlers.get(name) === handler) handlers.delete(name) },
      invoke: async (...args) => { calls.push(args); if (reject) throw failure },
    },
  }
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, 'preload.cjs'), 'utf8'), {
    require: id => { assert.equal(id, 'electron'); return electron },
  })
  const requests = [], deliver = id => handlers.get('node-window:select-session')({}, id)
  const stop = bridge.onSessionRequested(id => requests.push(id))
  deliver('a'.repeat(32))
  stop()
  deliver('b'.repeat(32))
  assert.deepEqual(requests, ['default', 'a'.repeat(32)])
  bridge.onSessionRequested(id => requests.push(id))()
  assert.equal(requests.at(-1), 'b'.repeat(32))
  const visibility = []
  const invoke = electron.ipcRenderer.invoke
  let resolveVisibility
  electron.ipcRenderer.invoke = (channel, ...args) => channel === 'node-window:visibility'
    ? new Promise(resolve => { resolveVisibility = resolve }) : invoke(channel, ...args)
  const stopVisibility = bridge.onVisibilityChanged(visible => visibility.push(visible))
  resolveVisibility(false)
  await Promise.resolve()
  handlers.get('node-window:visibility')({}, true)
  assert.deepEqual(visibility, [false, true])
  stopVisibility()
  assert.equal(handlers.has('node-window:visibility'), false)
  const stopPending = bridge.onVisibilityChanged(visible => visibility.push(visible))
  handlers.get('node-window:visibility')({}, false)
  resolveVisibility(true)
  await Promise.resolve()
  stopPending()
  assert.deepEqual(visibility, [false, true, false])
  await bridge.copyText('中文\ntext')
  assert.deepEqual(calls, [['node-window:copy-text', '中文\ntext']])
  assert.equal(bridge.invoke, undefined)
  bridge.beginResize('nw'); bridge.moveResize(); bridge.endResize()
  assert.deepEqual(calls.slice(1), [['node-window:resize-start', 'nw'], ['node-window:resize-move'], ['node-window:resize-end']])
  await bridge.getAlwaysOnTop()
  await bridge.setAlwaysOnTop(true)
  await bridge.setAlwaysOnTop(false)
  assert.deepEqual(calls.slice(-3), [['node-window:get-always-on-top'], ['node-window:set-always-on-top', true], ['node-window:set-always-on-top', false]])
  await bridge.toggleFullScreen()
  assert.deepEqual(calls.at(-1), ['node-window:toggle-full-screen'])
  await bridge.openInWorkspace('default')
  assert.deepEqual(calls.at(-1), ['node-window:open-in-workspace', 'default'])
  reject = true
  await assert.rejects(bridge.copyText('failure'), error => error === failure)
})
