import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { createRenderer, h, markRaw, nextTick } from 'vue'
import NodeSessionsPanel from '../src/components/NodeSessionsPanel.vue'
import {
  partitionNodeSessions,
  pickFallbackSession,
  pickInitialSession,
  pickNextSessionAfterArchive,
} from '../src/composables/nodeSessionPartitions'
import {
  listNodeSessions,
  readSessionDraft,
  readSessionHistory,
  readSessionLive,
  updateNodeSession,
  type NodeSession,
} from '../src/nodeSessionsApi'

vi.mock('../src/composables/useAppEventStream', () => ({ subscribeAppEvents: vi.fn(() => vi.fn()) }))
vi.mock('../src/knowledgeSelection', () => ({ loadKnowledgeOptions: vi.fn() }))
vi.mock('../src/nodeSessionsApi', () => ({
  acknowledgeSessionCompletion: vi.fn(),
  listNodeSessions: vi.fn(),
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

type Element = { type?: string; text?: string; children: Element[]; parent: Element | null; props: Record<string, unknown> }
const element = (): Element => ({ children: [], parent: null, props: {} })
const body = element()
const renderer = createRenderer<Element, Element>({
  createElement: type => markRaw({ ...element(), type }),
  querySelector: selector => selector === 'body' ? body : null,
  createText: text => ({ ...element(), text }),
  createComment: element,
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
  remove(node) { if (node.parent) node.parent.children.splice(node.parent.children.indexOf(node), 1) },
})
const walk = (node: Element): Element[] => [node, ...node.children.flatMap(walk)]
const textOf = (node: Element): string => (node.text ?? '') + node.children.map(textOf).join('')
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

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  vi.stubGlobal('window', { addEventListener: vi.fn(), removeEventListener: vi.fn() })
  vi.stubGlobal('document', {
    visibilityState: 'visible',
    hasFocus: () => true,
    querySelector: () => null,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  })
  vi.mocked(readSessionDraft).mockResolvedValue({ revision: null, draft: { text: '', attachments: [], skills: [] } })
  vi.mocked(readSessionHistory).mockResolvedValue([])
  vi.mocked(readSessionLive).mockResolvedValue(idle)
})
afterEach(() => {
  unmount?.()
  unmount = undefined
  vi.unstubAllGlobals()
  vi.clearAllMocks()
})

test('partitionNodeSessions separates regular, group, and archived sessions and tracks group status', () => {
  const g1: NodeSession = { ...base, id: 'g1', title: '组汇报：1', category: 'group', unread_completion_id: 'a'.repeat(32) }
  const g2: NodeSession = { ...base, id: 'g2', title: '组求助：2', category: 'group', processing: true, unread_completion_id: 'b'.repeat(32) }
  const archivedGroup: NodeSession = { ...base, id: 'g3', title: '组异常：已归档', category: 'group', archived: true, unread_completion_id: 'c'.repeat(32) }
  const partitions = partitionNodeSessions([g1, base, g2, archivedGroup])

  expect(partitions.regular.map(item => item.id)).toEqual(['default'])
  expect(partitions.group.map(item => item.id)).toEqual(['g1', 'g2'])
  expect(partitions.archived.map(item => item.id)).toEqual(['g3'])
  expect(partitions.groupProcessing).toBe(true)
  expect(partitions.groupUnreadCount).toBe(1)
  expect(pickInitialSession([g1, base], '')?.id).toBe('default')
  expect(pickInitialSession([g1, base], 'g1')?.id).toBe('g1')
  expect(pickFallbackSession([g1, archivedGroup])?.id).toBe('g1')

  const afterArchivingFirstGroup = [
    { ...g1, archived: true },
    base,
    g2,
    archivedGroup,
  ]
  expect(pickNextSessionAfterArchive(afterArchivingFirstGroup, 0, { ...g1, archived: true })?.id).toBe('g2')
  const afterArchivingLastGroup = [
    { ...g1, archived: true },
    base,
    { ...g2, archived: true },
    archivedGroup,
  ]
  expect(pickNextSessionAfterArchive(afterArchivingLastGroup, 2, { ...g2, archived: true })?.id).toBe('default')
})

test('NodeSessionsPanel collapses group sessions into 组消息 with unread/processing indicator and opens when selected', async () => {
  const unreadId = 'd'.repeat(32)
  const g1: NodeSession = { ...base, id: 'g1', title: '组汇报：视觉测量口径', category: 'group', unread_completion_id: unreadId }
  const g2: NodeSession = { ...base, id: 'g2', title: '组求助：击败武轩', category: 'group' }
  const archivedRow: NodeSession = { ...base, id: 'a1', title: '旧归档', archived: true }
  let rows: NodeSession[] = [g1, base, g2, archivedRow]
  vi.mocked(listNodeSessions).mockImplementation(async () => ({ sessions: [...rows] }))
  vi.mocked(updateNodeSession).mockImplementation(async (_target, id, changes) => {
    rows = rows.map(row => row.id === id ? { ...row, ...changes } : row)
    return rows.find(row => row.id === id)!
  })

  const root = element()
  const app = renderer.createApp({ render: () => h(NodeSessionsPanel, target) })
  app.mount(root)
  unmount = () => app.unmount()
  await flush()

  // Initial selection prefers the regular session so 组消息 starts collapsed.
  expect(walk(root).find(node => node.props['aria-current'] === 'true')?.props['aria-label']).toBe('普通会话')
  const groupDetails = () => walk(root).find(node => node.type === 'details' && node.props.class === 'session-group-section')
  expect(groupDetails()).toBeDefined()
  expect(groupDetails()!.props.open).toBeUndefined()
  const groupSummary = walk(groupDetails()!).find(node => node.type === 'summary')!
  expect(textOf(groupSummary)).toContain('组消息')
  expect(textOf(groupSummary)).toContain('2')
  expect(walk(groupSummary).some(node => node.props.class === 'session-summary-unread-dot')).toBe(true)

  // Selecting a group session opens the 组消息 details section.
  const groupRow = walk(groupDetails()!).find(node => String(node.props['aria-label']).startsWith('组汇报：视觉测量口径'))!
  ;(groupRow.props.onClick as () => void)()
  await flush()
  expect(groupDetails()!.props.open).toBe(true)
  expect(walk(root).find(node => node.props['aria-current'] === 'true')?.props['aria-label']).toContain('组汇报：视觉测量口径')

  // Archiving a group session selects the next remaining group session.
  const archiveBtn = walk(root).find(node => node.type === 'button' && textOf(node).trim() === '归档')!
  ;(archiveBtn.props.onClick as () => void)()
  await flush()
  expect(walk(root).find(node => node.props['aria-current'] === 'true')?.props['aria-label']).toBe('组求助：击败武轩')
  expect(textOf(walk(groupDetails()!).find(node => node.type === 'summary')!)).toContain('1')
})
