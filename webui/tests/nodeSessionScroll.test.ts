import { afterEach, describe, expect, it, vi } from 'vitest'
import { effectScope, nextTick, ref, shallowRef, watch } from 'vue'
import { getNodeSessionScrollPosition, forgetNodeSessionScrollPosition, type SessionScrollPosition } from '../src/composables/nodeSessionScrollPositions'
import { useNodeSessionScroll } from '../src/composables/useNodeSessionScroll'

const scopes: ReturnType<typeof effectScope>[] = []
afterEach(() => { scopes.splice(0).forEach(scope => scope.stop()) })

function container(height: number) {
  let top = 0
  return {
    scrollHeight: height, clientHeight: 600,
    get scrollTop() { return top },
    set scrollTop(value: number) { top = Math.max(0, Math.min(value, this.scrollHeight - this.clientHeight)) },
  } as HTMLElement
}

function mount(position: SessionScrollPosition, initialHeight = 600) {
  const scope = effectScope()
  scopes.push(scope)
  const feed = shallowRef<HTMLElement | null>(container(initialHeight))
  const ready = ref(false)
  const height = ref(initialHeight)
  const live = ref('')
  const prepare = vi.fn()
  const scroll = scope.run(() => {
    const scroll = useNodeSessionScroll(feed, position, ready, [height, live], prepare)
    // Simulate layout changes during rendering, after the pre-flush measurement.
    watch(height, value => { if (feed.value) Object.assign(feed.value, { scrollHeight: value }) }, { flush: 'post' })
    return scroll
  })!
  return { scope, feed, ready, height, live, prepare, ...scroll }
}

async function render() { await nextTick(); await nextTick() }

describe('session reading position', () => {
  it('restores three previously opened agents after their panels are destroyed', async () => {
    const targets = ['reader-a', 'reader-b', 'reader-c'].map(nodeId => ({ graphId: 'reading', nodeId }))
    for (const [index, target] of targets.entries()) {
      const state = mount(getNodeSessionScrollPosition(target, 'default'), 20000)
      state.ready.value = true
      await render()
      expect(state.feed.value!.scrollTop).toBe(19400)
      state.feed.value!.scrollTop = 1000 + index * 2000
      // Switching can unmount before the browser dispatches the scroll event.
      state.scope.stop()
    }
    for (const [index, target] of targets.entries()) {
      const state = mount(getNodeSessionScrollPosition(target, 'default'))
      state.height.value = 25000 // More messages arrived while reading another agent.
      state.ready.value = true
      await render()
      expect(state.feed.value!.scrollTop).toBe(1000 + index * 2000)
      state.scope.stop()
      forgetNodeSessionScrollPosition(target, 'default')
    }
  })

  it('waits for history when a live response arrives first', async () => {
    const position = { top: 7500 }
    const state = mount(position, 1000)
    state.live.value = 'first live response'
    await render()
    state.rememberPosition()
    expect(position.top).toBe(7500)
    expect(state.prepare).not.toHaveBeenCalled()
    state.height.value = 20000
    state.ready.value = true
    await render()
    expect(state.feed.value!.scrollTop).toBe(7500)
    expect(position.top).toBe(7500)
  })

  it('retains the saved position when leaving before history has loaded', async () => {
    const position = { top: 7500 }
    const state = mount(position)
    state.live.value = 'loading'
    await render()
    state.scope.stop()
    expect(position.top).toBe(7500)
    state.height.value = 20000
    state.ready.value = true
    await render()
    expect(position.top).toBe(7500)
  })

  it('restores the beginning of history as a valid saved position', async () => {
    const position = { top: 0 }
    const state = mount(position, 20000)
    state.ready.value = true
    await render()
    expect(state.feed.value!.scrollTop).toBe(0)
    state.height.value = 25000
    await render()
    expect(state.feed.value!.scrollTop).toBe(0)
  })

  it('follows replies at the bottom and leaves a reader in history in place', async () => {
    const state = mount({}, 20000)
    state.ready.value = true
    await render()
    state.height.value = 25000
    await render()
    expect(state.feed.value!.scrollTop).toBe(24400)
    state.feed.value!.scrollTop = 1200
    state.rememberPosition()
    state.height.value = 30000
    await render()
    expect(state.feed.value!.scrollTop).toBe(1200)
  })

  it('resumes bottom following after sending a message resets the position', async () => {
    const position: SessionScrollPosition = { top: 1000 }
    const state = mount(position, 20000)
    state.ready.value = true
    await render()
    position.top = undefined
    state.live.value = 'new reply'
    await render()
    expect(state.feed.value!.scrollTop).toBe(19400)
  })

  it('clamps the saved offset if messages were deleted', async () => {
    const state = mount({ top: 15000 }, 3000)
    state.ready.value = true
    await render()
    expect(state.feed.value!.scrollTop).toBe(2400)
  })

  it('opens at the end when the feed mounts after the history is ready', async () => {
    const state = mount({})
    state.feed.value = null
    state.ready.value = true
    await render()
    state.feed.value = container(20000)
    await render()
    expect(state.feed.value!.scrollTop).toBe(19400)
  })

  it('stays pinned to the new bottom when returning to an agent left at the bottom', async () => {
    const position: SessionScrollPosition = {}
    const first = mount(position, 20000)
    first.ready.value = true
    await render()
    expect(first.feed.value!.scrollTop).toBe(19400)
    first.scope.stop()
    expect(position.atBottom).toBe(true)

    const second = mount(position, 25000)
    second.ready.value = true
    await render()
    expect(second.feed.value!.scrollTop).toBe(24400)
    second.scope.stop()
  })

  it('re-pins to bottom on container resize and media load only while following bottom', async () => {
    let onResize: ResizeObserverCallback | undefined
    class FakeElement {
      scrollHeight = 20000
      clientHeight = 600
      private top = 0
      listeners = new Map<string, Set<() => void>>()
      get scrollTop() { return this.top }
      set scrollTop(value: number) { this.top = Math.max(0, Math.min(value, this.scrollHeight - this.clientHeight)) }
      addEventListener(type: string, fn: () => void) {
        if (!this.listeners.has(type)) this.listeners.set(type, new Set())
        this.listeners.get(type)!.add(fn)
      }
      removeEventListener(type: string, fn: () => void) { this.listeners.get(type)?.delete(fn) }
      emit(type: string) { this.listeners.get(type)?.forEach(fn => fn()) }
    }
    vi.stubGlobal('Element', FakeElement)
    vi.stubGlobal('ResizeObserver', class {
      constructor(cb: ResizeObserverCallback) { onResize = cb }
      observe() {}
      disconnect() {}
    })
    try {
      const scope = effectScope()
      scopes.push(scope)
      const el = new FakeElement()
      const feed = shallowRef<HTMLElement | null>(el as unknown as HTMLElement)
      const ready = ref(true)
      const position: SessionScrollPosition = {}
      const scroll = scope.run(() => useNodeSessionScroll(feed, position, ready, [], vi.fn()))!
      await render()
      expect(el.scrollTop).toBe(19400)

      // Bottom chrome grows -> clientHeight shrinks -> stays pinned to bottom.
      el.clientHeight = 480
      onResize?.([], {} as ResizeObserver)
      expect(el.scrollTop).toBe(19520)

      // Lazy image finishes loading -> scrollHeight grows -> stays pinned to bottom.
      el.scrollHeight = 20200
      el.emit('load')
      expect(el.scrollTop).toBe(19720)

      // User scrolls up into history -> resize and media load must not yank scrollTop.
      el.scrollTop = 4000
      scroll.rememberPosition()
      el.clientHeight = 420
      onResize?.([], {} as ResizeObserver)
      el.scrollHeight = 20400
      el.emit('load')
      expect(el.scrollTop).toBe(4000)
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('isolates services, projects, agents and sessions and forgets cleared sessions', () => {
    const target = { graphId: 'isolation', nodeId: 'agent' }
    const original = getNodeSessionScrollPosition(target, 'default', 'pc-a')
    original.top = 1234
    expect(getNodeSessionScrollPosition(target, 'default', 'pc-a')).toBe(original)
    for (const other of [
      getNodeSessionScrollPosition(target, 'default', 'pc-b'),
      getNodeSessionScrollPosition({ ...target, graphId: 'other' }, 'default', 'pc-a'),
      getNodeSessionScrollPosition({ ...target, nodeId: 'other' }, 'default', 'pc-a'),
      getNodeSessionScrollPosition(target, 'other', 'pc-a'),
    ]) expect(other.top).toBeUndefined()
    forgetNodeSessionScrollPosition(target, 'default', 'pc-a')
    expect(getNodeSessionScrollPosition(target, 'default', 'pc-a').top).toBeUndefined()
  })
})
