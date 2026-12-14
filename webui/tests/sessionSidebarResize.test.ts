import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createRenderer, h, markRaw, nextTick, ref } from 'vue'
import * as Vue from 'vue'
import { compile } from '@vue/compiler-dom'
import { compileScript, parse } from '@vue/compiler-sfc'
import { readFileSync } from 'node:fs'
import NodeSessionsPanel from '../src/components/NodeSessionsPanel.vue'
import { listNodeSessions } from '../src/nodeSessionsApi'
import {
  resetSharedSessionSidebarWidthForTests,
  SESSION_SIDEBAR_DEFAULT_WIDTH,
  SESSION_SIDEBAR_MIN_WIDTH,
  SESSION_SIDEBAR_WIDTH_KEY,
  useSessionSidebarWidth,
} from '../src/composables/useSessionSidebarWidth'

vi.mock('../src/composables/useAppEventStream', () => ({ subscribeAppEvents: vi.fn(() => vi.fn()) }))
vi.mock('../src/knowledgeSelection', () => ({ loadKnowledgeOptions: vi.fn() }))
vi.mock('../src/nodeSessionsApi', () => ({
  acknowledgeSessionCompletion: vi.fn(),
  listNodeSessions: vi.fn(async () => ({ sessions: [] })),
  readSessionHistory: vi.fn(),
  readSessionLive: vi.fn(),
  copyNodeSession: vi.fn(),
  createNodeSession: vi.fn(),
  updateNodeSession: vi.fn(),
  stopSessionTurn: vi.fn(),
  clearArchivedSessions: vi.fn(),
  deleteSessionHistory: vi.fn(),
  depositNodeSession: vi.fn(),
  moveNodeSession: vi.fn(),
  readSessionDraft: vi.fn(async () => ({ revision: null, draft: { text: '', attachments: [], skills: [] } })),
}))
vi.mock('../src/components/QueuedMessages.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/MemorySaveDialog.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/MarkdownInteractionDialogs.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/MemoryTurnNavigation.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/MentionTextInput.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/ActionButton.vue', async () => {
  const { defineComponent, h } = await import('vue')
  return { default: defineComponent({ inheritAttrs: false, setup(_, { attrs, slots }) { return () => h('button', attrs, slots.default?.()) } }) }
})

const { descriptor } = parse(readFileSync(new URL('../src/components/NodeSessionsPanel.vue', import.meta.url), 'utf8'))
NodeSessionsPanel.render = new Function('Vue', compile(descriptor.template!.content, {
  mode: 'function',
  prefixIdentifiers: true,
  bindingMetadata: compileScript(descriptor, { id: 'sidebar-resize-test' }).bindings,
}).code)(Vue)

type HostEl = {
  type: string
  props: Record<string, unknown>
  children: HostEl[]
  parent: HostEl | null
  clientWidth?: number
  getBoundingClientRect?: () => { width: number }
}

function makeRenderer(sidebarRectWidth: { value: number }, containerClientWidth: { value: number }) {
  const mk = (type: string): HostEl => markRaw({ type, props: {}, children: [], parent: null })
  const renderer = createRenderer<HostEl, HostEl>({
    createElement: (type) => {
      const el = mk(type)
      if (type === 'section') {
        Object.defineProperty(el, 'clientWidth', { get: () => containerClientWidth.value })
      }
      if (type === 'nav') {
        el.getBoundingClientRect = () => ({ width: sidebarRectWidth.value })
      }
      return el
    },
    createText: () => mk('text'),
    createComment: () => mk('comment'),
    setText() {},
    setElementText(el) { el.children = [] },
    patchProp(el, key, _prev, next) { el.props[key] = next },
    insert(child, parent, anchor) {
      if (child.parent) child.parent.children.splice(child.parent.children.indexOf(child), 1)
      const index = anchor ? parent.children.indexOf(anchor) : -1
      parent.children.splice(index < 0 ? parent.children.length : index, 0, child)
      child.parent = parent
    },
    remove(child) { child.parent?.children.splice(child.parent.children.indexOf(child), 1) },
    parentNode: el => el.parent,
    nextSibling: el => el.parent?.children[el.parent.children.indexOf(el) + 1] || null,
  })
  return { mk, renderer }
}

function walk(root: HostEl): HostEl[] {
  return [root, ...root.children.flatMap(walk)]
}

function createMemoryStorage() {
  const store = new Map<string, string>()
  return {
    getItem: (key: string) => (store.has(key) ? store.get(key)! : null),
    setItem: (key: string, value: string) => { store.set(key, String(value)) },
    removeItem: (key: string) => { store.delete(key) },
    clear: () => { store.clear() },
  }
}

describe('session sidebar resize persistence', () => {
  let listeners: Map<string, Set<EventListener>>
  let storage: ReturnType<typeof createMemoryStorage>
  let unmount: (() => void) | undefined

  beforeEach(() => {
    storage = createMemoryStorage()
    listeners = new Map()
    const fakeWindow = {
      localStorage: storage,
      location: { pathname: '/', search: '', hash: '' },
      addEventListener(type: string, fn: EventListener) {
        let bucket = listeners.get(type)
        if (!bucket) { bucket = new Set(); listeners.set(type, bucket) }
        bucket.add(fn)
      },
      removeEventListener(type: string, fn: EventListener) {
        listeners.get(type)?.delete(fn)
      },
      dispatch(type: string, event: any) {
        for (const fn of [...(listeners.get(type) ?? [])]) fn(event)
      },
    }
    vi.stubGlobal('window', fakeWindow)
    vi.stubGlobal('document', { body: { style: { cursor: '', userSelect: '' } } })
    resetSharedSessionSidebarWidthForTests()
  })

  afterEach(() => {
    unmount?.()
    unmount = undefined
    vi.unstubAllGlobals()
  })

  it('drags to resize, clamps bounds, persists across agent switches and reopen, and resets on dblclick/Home', async () => {
    storage.setItem(SESSION_SIDEBAR_WIDTH_KEY, '248')
    resetSharedSessionSidebarWidthForTests()

    const sidebarRect = { value: 248 }
    const containerWidth = { value: 800 }
    const { mk, renderer } = makeRenderer(sidebarRect, containerWidth)
    const root = mk('root')
    const nodeId = ref('agent-1')
    const app = renderer.createApp({
      render: () => h(NodeSessionsPanel, { key: nodeId.value, graphId: 'g', nodeId: nodeId.value }),
    })
    app.provide(Vue.ssrContextKey, { modules: new Set() })
    app.mount(root)
    unmount = () => app.unmount()
    await nextTick()

    const findSection = () => walk(root).find(el => el.type === 'section' && el.props.class && String(el.props.class).includes('node-sessions'))!
    const findHandle = () => walk(root).find(el => el.props.role === 'separator')!

    expect(findSection().props.style).toEqual({ '--session-sidebar-width': '248px' })
    expect(findHandle().props['aria-valuenow']).toBe(248)

    // Drag right by 80px -> 328px (clamped cleanly within 50% of 800px = 400px).
    const fakeWin = globalThis.window as unknown as { dispatch: (t: string, e: any) => void }
    ;(findHandle().props.onPointerdown as (e: any) => void)({
      button: 0,
      clientX: 250,
      preventDefault: vi.fn(),
      stopPropagation: vi.fn(),
    })
    fakeWin.dispatch('pointermove', { clientX: 330, preventDefault: vi.fn() })
    await nextTick()
    expect(findSection().props.style).toEqual({ '--session-sidebar-width': '328px' })
    expect(String(findSection().props.class)).toContain('is-resizing-sidebar')

    fakeWin.dispatch('pointerup', {})
    await nextTick()
    expect(storage.getItem(SESSION_SIDEBAR_WIDTH_KEY)).toBe('328')
    expect(String(findSection().props.class)).not.toContain('is-resizing-sidebar')

    // Drag past half container width (400px) -> clamped to 400px, and below min -> clamped to 120px.
    sidebarRect.value = 328
    ;(findHandle().props.onPointerdown as (e: any) => void)({ button: 0, clientX: 330 })
    fakeWin.dispatch('pointermove', { clientX: 900 })
    fakeWin.dispatch('pointerup', {})
    await nextTick()
    expect(findSection().props.style).toEqual({ '--session-sidebar-width': '400px' })

    sidebarRect.value = 400
    ;(findHandle().props.onPointerdown as (e: any) => void)({ button: 0, clientX: 400 })
    fakeWin.dispatch('pointermove', { clientX: 50 })
    fakeWin.dispatch('pointerup', {})
    await nextTick()
    expect(findSection().props.style).toEqual({ '--session-sidebar-width': `${SESSION_SIDEBAR_MIN_WIDTH}px` })

    // Keyboard resize persists and switching to another agent preserves width.
    ;(findHandle().props.onKeydown as (e: any) => void)({ key: 'ArrowRight', shiftKey: true, preventDefault: vi.fn() })
    await nextTick()
    expect(storage.getItem(SESSION_SIDEBAR_WIDTH_KEY)).toBe('152')

    nodeId.value = 'agent-2'
    await nextTick()
    await nextTick()
    expect(findSection().props.style).toEqual({ '--session-sidebar-width': '152px' })

    // Double-click restores default 160px and persists for next reopen.
    ;(findHandle().props.onDblclick as (e: any) => void)({ preventDefault: vi.fn(), stopPropagation: vi.fn() })
    await nextTick()
    expect(storage.getItem(SESSION_SIDEBAR_WIDTH_KEY)).toBe(String(SESSION_SIDEBAR_DEFAULT_WIDTH))

    // Verify mobile layout omits desktop resize handle and inline width.
    const mobileRoot = mk('root')
    const mobileApp = renderer.createApp(NodeSessionsPanel, { graphId: 'g', nodeId: 'agent-2', mobile: true })
    mobileApp.provide(Vue.ssrContextKey, { modules: new Set() })
    mobileApp.mount(mobileRoot)
    await nextTick()
    expect(walk(mobileRoot).some(el => el.props.role === 'separator')).toBe(false)
    mobileApp.unmount()
  })

  it('shows copy-session action for both acp_agent_node and agent_node', async () => {
    vi.stubGlobal('document', {
      visibilityState: 'visible',
      hasFocus: () => true,
      querySelector: () => null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    })
    vi.mocked(listNodeSessions).mockResolvedValue({
      sessions: [{
        id: 'default', title: 'default', created_at: '', archived: false,
        title_source: 'pending', processing: false, unread_completion_id: null, read_completion_cursor: null,
      }],
    })
    const hasCopyButton = async (nodeType: string) => {
      const { mk, renderer } = makeRenderer({ value: 160 }, { value: 900 })
      const root = mk('root')
      const app = renderer.createApp(NodeSessionsPanel, { graphId: 'g', nodeId: 'n', nodeType })
      app.provide(Vue.ssrContextKey, { modules: new Set() })
      app.mount(root)
      await nextTick(); await nextTick(); await nextTick()
      const found = walk(root).some(el => el.type === 'button' && el.props.title === '复制对话历史并打开新会话')
      app.unmount()
      return found
    }
    expect(await hasCopyButton('acp_agent_node')).toBe(true)
    expect(await hasCopyButton('agent_node')).toBe(true)
  })

  it('ignores non-numeric storage values cleanly', () => {
    storage.setItem(SESSION_SIDEBAR_WIDTH_KEY, 'not-a-number')
    resetSharedSessionSidebarWidthForTests()
    const { mk, renderer } = makeRenderer({ value: 0 }, { value: 0 })
    let observed = 0
    const app = renderer.createApp({
      setup() {
        const { sidebarWidth } = useSessionSidebarWidth(ref(null), ref(null))
        observed = sidebarWidth.value
        return () => h('div')
      },
    })
    const root = mk('root')
    app.mount(root)
    expect(observed).toBe(SESSION_SIDEBAR_DEFAULT_WIDTH)
    app.unmount()
  })
})
