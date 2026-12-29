import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { createRenderer, h, markRaw, nextTick } from 'vue'
import NodeSessionsPanel from '../src/components/NodeSessionsPanel.vue'
import { copyText } from '../src/clipboard'
import { setLocale } from '../src/i18n'
import {
  listNodeSessions,
  readSessionDraft,
  readSessionHistory,
  readSessionLive,
  type NodeSession,
} from '../src/nodeSessionsApi'

vi.mock('../src/clipboard', () => ({ copyText: vi.fn() }))
vi.mock('../src/composables/useAppEventStream', () => ({ subscribeAppEvents: vi.fn(() => vi.fn()) }))
vi.mock('../src/knowledgeSelection', () => ({ loadKnowledgeOptions: vi.fn() }))
vi.mock('../src/nodeSessionsApi', () => ({
  acknowledgeSessionCompletion: vi.fn(),
  listNodeSessions: vi.fn(),
  markGroupTasksRead: vi.fn(),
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

type HostNode = {
  type?: string
  text?: string
  children: HostNode[]
  parent: HostNode | null
  props: Record<string, unknown>
  offsetWidth: number
  offsetHeight: number
  querySelector: () => null
}
const createHostNode = (type?: string, text?: string): HostNode => markRaw({
  type,
  text,
  children: [],
  parent: null,
  props: {},
  offsetWidth: 180,
  offsetHeight: 48,
  querySelector: () => null,
})
const body = createHostNode('body')
const renderer = createRenderer<HostNode, HostNode>({
  createElement: type => createHostNode(type),
  querySelector: selector => selector === 'body' ? body : null,
  createText: text => createHostNode('#text', text),
  createComment: () => createHostNode('#comment'),
  setText(node, text) { node.text = text },
  setElementText(node, text) { node.children = []; node.text = text },
  parentNode: node => node.parent,
  nextSibling: node => node.parent?.children[node.parent.children.indexOf(node) + 1] ?? null,
  patchProp(node, key, _old, value) { node.props[key] = value },
  insert(node, parent, anchor) {
    if (node.parent) node.parent.children.splice(node.parent.children.indexOf(node), 1)
    const index = anchor ? parent.children.indexOf(anchor) : -1
    parent.children.splice(index < 0 ? parent.children.length : index, 0, node)
    node.parent = parent
  },
  remove(node) {
    if (node.parent) node.parent.children.splice(node.parent.children.indexOf(node), 1)
    node.parent = null
  },
})

const walk = (node: HostNode): HostNode[] => [node, ...node.children.flatMap(walk)]
const textOf = (node: HostNode): string => (node.text ?? '') + node.children.map(textOf).join('')
const flush = async () => { for (let i = 0; i < 8; i++) await nextTick() }

const base: NodeSession = {
  id: 'default',
  title: '普通会话',
  created_at: '',
  archived: false,
  category: 'default',
  title_source: 'automatic',
  processing: false,
  unread_completion_id: null,
  read_completion_cursor: null,
}
const idle = {
  history_version: 'empty',
  unread_completion_id: null,
  active_turn_id: '',
  node_state: 'idle',
  live_message: '',
  thinking_message: '',
  activity_blocks: [],
}
const target = { graphId: 'g', nodeId: 'n' }
let unmount: (() => void) | undefined
let windowTarget: EventTarget & { innerWidth: number; innerHeight: number }

beforeEach(() => {
  body.children = []
  windowTarget = Object.assign(new EventTarget(), { innerWidth: 1024, innerHeight: 768 })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  vi.stubGlobal('window', windowTarget)
  vi.stubGlobal('document', Object.assign(new EventTarget(), {
    visibilityState: 'visible',
    hasFocus: () => true,
    querySelector: () => null,
    documentElement: {},
  }))
  vi.mocked(copyText).mockResolvedValue(undefined)
  vi.mocked(readSessionDraft).mockResolvedValue({ revision: null, draft: { text: '', attachments: [], skills: [] } })
  vi.mocked(readSessionHistory).mockResolvedValue([])
  vi.mocked(readSessionLive).mockResolvedValue(idle)
  setLocale('zh-CN')
})

afterEach(() => {
  unmount?.()
  unmount = undefined
  body.children = []
  vi.unstubAllGlobals()
  vi.clearAllMocks()
  setLocale('en-US')
})

function findSessionButton(root: HostNode, titlePrefix: string) {
  return walk(root).find(node => node.type === 'button'
    && node.props.class === 'session-row'
    && String(node.props['aria-label'] || '').startsWith(titlePrefix))
}

function triggerContextMenu(button: HostNode, x = 140, y = 220) {
  const preventDefault = vi.fn()
  const stopPropagation = vi.fn()
  ;(button.props.onContextmenu as (event: unknown) => void)({
    type: 'contextmenu',
    clientX: x,
    clientY: y,
    preventDefault,
    stopPropagation,
    currentTarget: null,
  })
  return { preventDefault, stopPropagation }
}

function menuButtons() {
  return walk(body).filter(node => node.type === 'button' && node.props.role === 'menuitem')
}

test('right-clicking regular, group, and archived sessions copies session ID without switching selection', async () => {
  const groupSession: NodeSession = {
    ...base,
    id: '551237e5c3c95166bdbad16a83b2eb46',
    title: '组任务：复核 TODO.md',
    category: 'group',
    group_task: true,
    processing: true,
  }
  const archivedSession: NodeSession = {
    ...base,
    id: 'arch-session-999',
    title: '旧会话',
    archived: true,
  }
  vi.mocked(listNodeSessions).mockResolvedValue({ sessions: [base, groupSession, archivedSession] })

  const root = createHostNode('div')
  const app = renderer.createApp({ render: () => h(NodeSessionsPanel, target) })
  app.mount(root)
  unmount = () => app.unmount()
  await flush()

  const selectedLabel = () => walk(root).find(node => node.props['aria-current'] === 'true')?.props['aria-label']
  expect(selectedLabel()).toBe('普通会话')

  for (const [titlePrefix, expectedId] of [
    ['组任务：复核 TODO.md', groupSession.id],
    ['旧会话', archivedSession.id],
    ['普通会话', base.id],
  ] as const) {
    const rowButton = findSessionButton(root, titlePrefix)
    expect(rowButton).toBeDefined()
    const event = triggerContextMenu(rowButton!)
    expect(event.preventDefault).toHaveBeenCalledTimes(1)
    expect(event.stopPropagation).toHaveBeenCalledTimes(1)
    await flush()

    const items = menuButtons()
    expect(items).toHaveLength(1)
    expect(textOf(items[0]).trim()).toBe('复制会话 ID')
    expect(items[0].props.title).toBe(expectedId)

    ;(items[0].props.onClick as (ev: Event) => void)(new Event('click'))
    await flush()
    expect(copyText).toHaveBeenLastCalledWith(expectedId)
    expect(menuButtons()).toHaveLength(0)
    expect(selectedLabel()).toBe('普通会话')
  }
})

test('works in read-only mode, localizes pending state, surfaces copy errors, and closes on Escape', async () => {
  const session: NodeSession = { ...base, id: 'readonly-session-123', title: '只读会话' }
  vi.mocked(listNodeSessions).mockResolvedValue({ sessions: [session] })

  const root = createHostNode('div')
  const app = renderer.createApp({ render: () => h(NodeSessionsPanel, { ...target, readOnly: true }) })
  app.mount(root)
  unmount = () => app.unmount()
  await flush()

  const rowButton = findSessionButton(root, '只读会话')!
  triggerContextMenu(rowButton)
  await flush()

  const pending = Promise.withResolvers<void>()
  vi.mocked(copyText).mockReturnValueOnce(pending.promise)
  ;(menuButtons()[0].props.onClick as (ev: Event) => void)(new Event('click'))
  await nextTick()
  expect(textOf(menuButtons()[0]).trim()).toBe('正在复制会话 ID…')

  setLocale('en-US')
  await nextTick()
  expect(textOf(menuButtons()[0]).trim()).toBe('Copying session ID…')

  pending.reject(new Error('clipboard unavailable'))
  await flush()
  expect(textOf(body)).toContain('Failed to copy session ID: clipboard unavailable')
  expect(menuButtons()).toHaveLength(1)

  const escapeEvent = Object.assign(new Event('keydown', { cancelable: true }), { key: 'Escape' })
  windowTarget.dispatchEvent(escapeEvent)
  await flush()
  expect(escapeEvent.defaultPrevented).toBe(true)
  expect(menuButtons()).toHaveLength(0)
})
