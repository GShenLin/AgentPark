import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { effectScope, nextTick, ref } from 'vue'

const hooks = vi.hoisted(() => ({ mount: [] as (() => void)[], unmount: [] as (() => void)[] }))
vi.mock('vue', async original => ({
  ...await original<typeof import('vue')>(),
  onMounted: (fn: () => void) => hooks.mount.push(fn),
  onUnmounted: (fn: () => void) => hooks.unmount.push(fn),
}))
import { useBoardReconnect } from '../src/portal/useBoardReconnect'

let scope: ReturnType<typeof effectScope>
let page: EventTarget & { visibilityState: string }
let browser: EventTarget
beforeEach(() => {
  vi.useFakeTimers()
  page = Object.assign(new EventTarget(), { visibilityState: 'visible' })
  browser = new EventTarget()
  vi.stubGlobal('document', page)
  vi.stubGlobal('window', browser)
  vi.stubGlobal('navigator', { onLine: true })
  scope = effectScope()
})
afterEach(() => {
  hooks.unmount.splice(0).forEach(fn => fn())
  scope.stop()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})
function mount() {
  const ready = ref(true)
  const canReconnect = vi.fn(() => true)
  const reconnect = vi.fn(async () => {})
  const onError = vi.fn()
  scope.run(() => useBoardReconnect({ ready, canReconnect, reconnect, onError }))
  hooks.mount.splice(0).forEach(fn => fn())
  return { ready, canReconnect, reconnect, onError }
}
describe('Board automatic reconnection', () => {
  it('retries with backoff and stops as soon as the session is restored', async () => {
    const connection = mount()
    connection.reconnect.mockRejectedValue(new Error('offline'))
    connection.ready.value = false
    await nextTick()
    await nextTick()
    expect(connection.reconnect).toHaveBeenCalledOnce()
    expect(connection.onError).toHaveBeenCalledWith(expect.objectContaining({ message: 'offline' }))
    await vi.advanceTimersByTimeAsync(999)
    expect(connection.reconnect).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(connection.reconnect).toHaveBeenCalledTimes(2)
    connection.reconnect.mockImplementation(async () => { connection.ready.value = true })
    await vi.advanceTimersByTimeAsync(2000)
    expect(connection.reconnect).toHaveBeenCalledTimes(3)
    await vi.advanceTimersByTimeAsync(60000)
    expect(connection.reconnect).toHaveBeenCalledTimes(3)
  })
  it('waits while backgrounded and deduplicates resume and online events', async () => {
    const connection = mount()
    let finish!: () => void
    connection.reconnect.mockImplementation(() => new Promise(resolve => { finish = resolve }))
    page.visibilityState = 'hidden'
    connection.ready.value = false
    await nextTick()
    expect(connection.reconnect).not.toHaveBeenCalled()
    page.visibilityState = 'visible'
    page.dispatchEvent(new Event('visibilitychange'))
    browser.dispatchEvent(new Event('online'))
    browser.dispatchEvent(new Event('pageshow'))
    expect(connection.reconnect).toHaveBeenCalledOnce()
    finish()
    await nextTick()
  })
  it('does not interfere with a healthy connection, login, restart, or an existing connection attempt', async () => {
    const connection = mount()
    page.dispatchEvent(new Event('visibilitychange'))
    expect(connection.reconnect).not.toHaveBeenCalled()
    connection.canReconnect.mockReturnValue(false)
    connection.ready.value = false
    await nextTick()
    browser.dispatchEvent(new Event('online'))
    expect(connection.reconnect).not.toHaveBeenCalled()
  })
  it('removes resume listeners when the portal is closed', async () => {
    const connection = mount()
    hooks.unmount.splice(0).forEach(fn => fn())
    connection.ready.value = false
    await nextTick()
    page.dispatchEvent(new Event('visibilitychange'))
    browser.dispatchEvent(new Event('online'))
    expect(connection.reconnect).not.toHaveBeenCalled()
  })
  it('pauses retries offline and immediately resumes when the network returns', async () => {
    const connection = mount()
    connection.ready.value = false
    await nextTick()
    await nextTick()
    Object.assign(navigator, { onLine: false })
    browser.dispatchEvent(new Event('offline'))
    await vi.advanceTimersByTimeAsync(60000)
    expect(connection.reconnect).toHaveBeenCalledOnce()
    Object.assign(navigator, { onLine: true })
    browser.dispatchEvent(new Event('online'))
    expect(connection.reconnect).toHaveBeenCalledTimes(2)
  })
  it('starts again when login or another connection attempt releases ownership', async () => {
    const ready = ref(false), busy = ref(true)
    const reconnect = vi.fn(async () => { ready.value = true })
    scope.run(() => useBoardReconnect({ ready, canReconnect: () => !busy.value, reconnect, onError: vi.fn() }))
    hooks.mount.splice(0).forEach(fn => fn())
    busy.value = false
    await nextTick()
    expect(reconnect).toHaveBeenCalledOnce()
  })
  it('cancels scheduled retries on unmount', async () => {
    const connection = mount()
    connection.ready.value = false
    await nextTick()
    await nextTick()
    hooks.unmount.splice(0).forEach(fn => fn())
    await vi.advanceTimersByTimeAsync(60000)
    expect(connection.reconnect).toHaveBeenCalledOnce()
  })
})
