// @vitest-environment happy-dom
import { createApp, h, nextTick, reactive, ref } from 'vue'
import { afterEach, describe, expect, it, vi } from 'vitest'
import MemoryMessageFeed from '../src/components/MemoryMessageFeed.vue'
import type { MessageEnvelope } from '../src/api'
import type { SessionScrollPosition } from '../src/composables/nodeSessionScrollPositions'

const cleanups: (() => void)[] = []
afterEach(() => {
  cleanups.splice(0).forEach(fn => fn())
  vi.restoreAllMocks()
})

function makeTurns(count: number): MessageEnvelope[] {
  const out: MessageEnvelope[] = []
  for (let i = 0; i < count; i += 1) {
    out.push(
      { id: `u-${i}`, role: 'user', parts: [{ type: 'text', text: `User turn ${i}` }] },
      { id: `a-${i}`, role: 'assistant', parts: [{ type: 'text', text: `Assistant reply ${i}` }] },
    )
  }
  return out
}

function mountFeed(initialMessages: MessageEnvelope[], scrollPosition?: SessionScrollPosition) {
  const scrollEl = document.createElement('div')
  Object.defineProperty(scrollEl, 'clientHeight', { value: 600, configurable: true })
  Object.defineProperty(scrollEl, 'clientWidth', { value: 800, configurable: true })
  document.body.appendChild(scrollEl)

  const messages = ref<MessageEnvelope[]>(initialMessages)
  const host = document.createElement('div')
  scrollEl.appendChild(host)
  const app = createApp({
    setup: () => () => h(MemoryMessageFeed, {
      messages: messages.value,
      markdownPreview: false,
      loadTurnDetails: async () => [],
      scrollElement: scrollEl,
      scrollPosition,
    }),
  })
  app.mount(host)
  cleanups.push(() => { app.unmount(); scrollEl.remove() })
  return {
    messages,
    scrollEl,
    host,
    renderedIndexes: () => Array.from(host.querySelectorAll<HTMLElement>('.virtual-feed-row'))
      .map(row => Number(row.getAttribute('data-index'))),
  }
}

describe('virtualized feed scroll stability on agent switch', () => {
  it('mounts bottom rows directly on first open without rendering top rows first', async () => {
    const position = reactive<SessionScrollPosition>({})
    const view = mountFeed([], position)
    await nextTick()
    expect(view.renderedIndexes()).toEqual([])

    view.messages.value = makeTurns(60)
    await nextTick()
    await nextTick()

    const indexes = view.renderedIndexes()
    expect(indexes.length).toBeGreaterThan(0)
    expect(indexes).not.toContain(0)
    expect(indexes[indexes.length - 1]).toBe(59)
  })

  it('restores a mid-history offset without first mounting and measuring row 0', async () => {
    const position = reactive<SessionScrollPosition>({ top: 4000, atBottom: false })
    const view = mountFeed([], position)
    await nextTick()

    view.messages.value = makeTurns(60)
    await nextTick()
    await nextTick()

    const indexes = view.renderedIndexes()
    expect(indexes.length).toBeGreaterThan(0)
    expect(indexes).not.toContain(0)
    expect(indexes[0]).toBeGreaterThan(10)
    expect(indexes[indexes.length - 1]).toBeLessThan(59)
  })

  it('starts at the end when returning to an agent that was left at the bottom', async () => {
    const position = reactive<SessionScrollPosition>({ top: 6000, atBottom: true })
    const view = mountFeed([], position)
    await nextTick()

    view.messages.value = makeTurns(60)
    await nextTick()
    await nextTick()

    const indexes = view.renderedIndexes()
    expect(indexes.length).toBeGreaterThan(0)
    expect(indexes).not.toContain(0)
    expect(indexes[indexes.length - 1]).toBe(59)
  })
})
