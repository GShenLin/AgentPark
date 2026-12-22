import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { effectScope, nextTick, ref } from 'vue'
import { useWorkAlertPresence, usesNativeWorkAlerts } from '../src/workAlertNodeWindow'

const api = vi.hoisted(() => ({ base: '' }))
vi.mock('../src/api', () => ({ getActiveApiBase: () => api.base }))

class Socket {
  static OPEN = 1
  static instances: Socket[] = []
  readyState = 0
  onopen: (() => void) | null = null
  onclose: (() => void) | null = null
  onerror: (() => void) | null = null
  sent: string[] = []
  closed = false
  constructor(readonly url: URL) { Socket.instances.push(this) }
  send(value: string) { this.sent.push(value) }
  open() { this.readyState = 1; this.onopen?.() }
  close() { this.closed = true; this.readyState = 3; this.onclose?.() }
}
let page: EventTarget & { visibilityState: string; hasFocus: () => boolean }
let browser: EventTarget & Record<string, any>
let focused: boolean
let cleanup: (() => void) | undefined

const presence = (graphId = 'g', nodeId = 'n') => JSON.stringify({ target: { graph_id: graphId, node_id: nodeId } })
const absent = '{"target":null}'

function mountPresence(target = ref<{ graphId: string; nodeId: string } | null>({ graphId: 'g', nodeId: 'n' })) {
  const scope = effectScope()
  cleanup = () => scope.stop()
  scope.run(() => useWorkAlertPresence(() => target.value))
  return target
}

beforeEach(() => {
  vi.useFakeTimers()
  api.base = ''
  Socket.instances = []
  focused = true
  page = Object.assign(new EventTarget(), { visibilityState: 'visible', hasFocus: () => focused })
  browser = Object.assign(new EventTarget(), {
    location: { href: 'http://127.0.0.1:8765/' }, matchMedia: () => ({ matches: false }),
  })
  vi.stubGlobal('window', browser)
  vi.stubGlobal('document', page)
  vi.stubGlobal('navigator', { platform: 'Win32' })
  vi.stubGlobal('WebSocket', Socket)
})
afterEach(() => { cleanup?.(); cleanup = undefined; vi.useRealTimers(); vi.unstubAllGlobals() })

it('does not report a remote Board as a local desktop conversation', () => {
  browser.location = new URL('http://127.0.0.1:8765/peer-board/' + 'a'.repeat(64))
  mountPresence()
  expect(usesNativeWorkAlerts()).toBe(false)
  expect(Socket.instances).toHaveLength(0)
})

it('keeps a visible conversation registered when it loses keyboard focus', () => {
  mountPresence()
  const socket = Socket.instances[0]!
  expect(socket.url.href).toBe('ws://127.0.0.1:8765/api/desktop/node-windows/focus')
  socket.open()
  expect(socket.sent).toEqual([presence()])
  focused = false
  browser.dispatchEvent(new Event('blur'))
  expect(socket.sent).toEqual([presence()])
  focused = true
  browser.dispatchEvent(new Event('focus'))
  expect(socket.sent.at(-1)).toBe(presence())
  browser.dispatchEvent(new Event('pagehide'))
  expect(socket.closed).toBe(true)
  vi.advanceTimersByTime(30000)
  expect(Socket.instances).toHaveLength(1)
})

it('reports switching nodes and closing the conversation without a browser focus change', async () => {
  const target = mountPresence(ref(null))
  const socket = Socket.instances[0]!
  socket.open()
  expect(socket.sent).toEqual([absent])
  target.value = { graphId: 'g', nodeId: 'n' }
  await nextTick()
  target.value = { graphId: 'next', nodeId: 'other' }
  await nextTick()
  target.value = null
  await nextTick()
  expect(socket.sent).toEqual([absent, presence(), presence('next', 'other'), absent])
})

it('clears presence for hidden tabs and reconnects after page restoration', () => {
  mountPresence()
  Socket.instances[0]!.open()
  page.visibilityState = 'hidden'
  page.dispatchEvent(new Event('visibilitychange'))
  expect(Socket.instances[0]!.sent.at(-1)).toBe(absent)
  browser.dispatchEvent(new Event('pagehide'))
  browser.dispatchEvent(new Event('pageshow'))
  Socket.instances[1]!.open()
  expect(Socket.instances[1]!.sent).toEqual([absent])
})

it('reconnects after backend restart and cancels retry on unmount', () => {
  const target = mountPresence()
  Socket.instances[0]!.open()
  Socket.instances[0]!.close()
  target.value = { graphId: 'new', nodeId: 'current' }
  vi.advanceTimersByTime(1000)
  expect(Socket.instances).toHaveLength(2)
  Socket.instances[1]!.open()
  expect(Socket.instances[1]!.sent).toEqual([presence('new', 'current')])
  Socket.instances[1]!.close()
  cleanup?.()
  vi.advanceTimersByTime(30000)
  expect(Socket.instances).toHaveLength(2)
})

it('uses native visibility for a detached window minimized while its document is still visible', () => {
  let reportVisibility!: (visible: boolean) => void
  const stop = vi.fn()
  browser.agentParkNodeWindow = { onVisibilityChanged: (report: (visible: boolean) => void) => {
    reportVisibility = report
    report(false)
    return stop
  } }
  browser.matchMedia = () => ({ matches: true })
  expect(usesNativeWorkAlerts()).toBe(true)
  mountPresence()
  const socket = Socket.instances[0]!
  socket.open()
  reportVisibility(true)
  reportVisibility(false)
  reportVisibility(true)
  expect(socket.sent).toEqual([absent, presence(), absent, presence()])
  cleanup?.()
  expect(stop).toHaveBeenCalledOnce()
})

it('also reports a local conversation in a narrow Windows browser', () => {
  browser.matchMedia = () => ({ matches: true })
  expect(usesNativeWorkAlerts()).toBe(true)
  mountPresence()
  Socket.instances[0]!.open()
  expect(Socket.instances[0]!.sent).toEqual([presence()])
})

it.each([
  ['remote site', 'https://agent.example/', '', 'Win32', false],
  ['remote API', 'http://127.0.0.1:8765/', 'http://192.168.1.2:8765', 'Win32', false],
  ['other local service', 'http://127.0.0.1:8765/', 'http://127.0.0.1:9999', 'Win32', false],
  ['non-Windows', 'http://127.0.0.1:8765/', '', 'Linux x86_64', false],
])('does not report %s as a local conversation', (_label, href, base, platform, mobile) => {
  browser.location.href = href
  browser.matchMedia = () => ({ matches: mobile })
  api.base = base
  vi.stubGlobal('navigator', { platform })
  expect(usesNativeWorkAlerts()).toBe(false)
  mountPresence()
  expect(Socket.instances).toHaveLength(0)
})
