import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { createRenderer, h, markRaw, nextTick, ref } from 'vue'
import NodeSessionsPanel from '../src/components/NodeSessionsPanel.vue'
import { t } from '../src/i18n'
import { acknowledgeSessionCompletion, clearArchivedSessions, copyNodeSession, createNodeSession, deleteSessionHistory, depositNodeSession, listNodeSessions, moveNodeSession,
  readSessionDraft, readSessionHistory, readSessionLive, updateNodeSession, type NodeSession, type SessionDraftSnapshot } from '../src/nodeSessionsApi'
import { loadKnowledgeOptions } from '../src/knowledgeSelection'
import { subscribeAppEvents } from '../src/composables/useAppEventStream'
import { notifyWorkAlertGraphEvent, useWorkAlerts } from '../src/composables/useWorkAlerts'

vi.mock('../src/composables/useAppEventStream', () => ({ subscribeAppEvents: vi.fn(() => vi.fn()) }))
vi.mock('../src/knowledgeSelection', () => ({ loadKnowledgeOptions: vi.fn() }))
vi.mock('../src/nodeSessionsApi', () => ({
  acknowledgeSessionCompletion: vi.fn(), listNodeSessions: vi.fn(), readSessionHistory: vi.fn(), readSessionLive: vi.fn(),
  copyNodeSession: vi.fn(), createNodeSession: vi.fn(), updateNodeSession: vi.fn(), stopSessionTurn: vi.fn(),
  clearArchivedSessions: vi.fn(), deleteSessionHistory: vi.fn(), depositNodeSession: vi.fn(), moveNodeSession: vi.fn(),
  readSessionDraft: vi.fn(async () => ({ revision: null, draft: { text: '', attachments: [], skills: [] } })),
}))
vi.mock('../src/components/QueuedMessages.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/MemorySaveDialog.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/MarkdownInteractionDialogs.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/MemoryTurnNavigation.vue', () => ({ default: { render: () => null } }))
// Session routing uses a structural renderer; browser editing has its own DOM suite.
vi.mock('../src/components/MentionTextInput.vue', async () => {
  const { defineComponent, h, ref } = await import('vue')
  return { default: defineComponent({
    props: ['modelValue', 'disabled', 'readonly', 'placeholder', 'ariaLabel'], emits: ['update:modelValue', 'paste'],
    setup(props, { attrs, emit, expose }) {
      const input = ref<HTMLTextAreaElement | null>(null)
      expose({ focus: (options?: FocusOptions) => input.value?.focus(options) })
      return () => h('textarea', { ...attrs, ref: input, value: props.modelValue,
        onInput: (event: Event) => emit('update:modelValue', (event.target as HTMLTextAreaElement).value),
        onPaste: (event: ClipboardEvent) => emit('paste', event) })
    },
  }) }
})

type Element = { type?: string; text?: string; children: Element[]; parent: Element | null; props: Record<string, unknown> }
const element = (): Element => ({ children: [], parent: null, props: {} })
const focus = vi.fn()
const body = element()
const renderer = createRenderer<Element, Element>({
  createElement: type => markRaw({ ...element(), type,
    ...(type === 'dialog' ? { showModal: vi.fn(), close: vi.fn() } : {}),
    ...(type === 'textarea' ? { focus, style: {}, offsetHeight: 52, clientHeight: 50, scrollHeight: 50 } : {}),
    ...(type === 'input' ? { focus: vi.fn(), select: vi.fn() } : {}),
  }),
  querySelector: selector => selector === 'body' ? body : null,
  createText: text => ({ ...element(), text }), createComment: element,
  setText(node, text) { node.text = text },
  setElementText(node, text) { node.children = []; node.text = text }, parentNode: node => node.parent,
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
const flush = async () => { for (let i = 0; i < 8; i++) await nextTick() }
const target = { graphId: 'g', nodeId: 'n' }
const base = { id: 'default', title: '当前会话', created_at: '', archived: false, title_source: 'automatic', processing: false,
  unread_completion_id: null, read_completion_cursor: null } satisfies NodeSession
const idle = { history_version: 'empty', unread_completion_id: null, active_turn_id: '', node_state: 'idle', live_message: '', thinking_message: '', activity_blocks: [] }
let unmount: (() => void) | undefined
const emptyDraft: SessionDraftSnapshot = { revision: null, draft: { text: '', attachments: [], skills: [] } }
beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  vi.mocked(readSessionDraft).mockResolvedValue(emptyDraft)
})
afterEach(() => { unmount?.(); vi.useRealTimers(); vi.unstubAllGlobals(); vi.clearAllMocks() })

test.each([false, true])('new session focuses the mounted textarea after draft loading (mobile: %s)', async mobile => {
  vi.stubGlobal('window', { addEventListener: vi.fn(), removeEventListener: vi.fn() })
  vi.stubGlobal('document', { visibilityState: 'visible', hasFocus: () => true,
    querySelector: () => null, addEventListener: vi.fn(), removeEventListener: vi.fn() })
  const created = { ...base, id: 'new-session', title: '新会话' }
  let rows = [base]
  vi.mocked(listNodeSessions).mockImplementation(async () => ({ sessions: [...rows] }))
  vi.mocked(createNodeSession).mockImplementation(async () => { rows = [created, ...rows]; return created })
  vi.mocked(readSessionHistory).mockResolvedValue([])
  vi.mocked(readSessionLive).mockResolvedValue(idle)
  let resolveDraft!: (draft: SessionDraftSnapshot) => void
  const pendingDraft = new Promise<SessionDraftSnapshot>(resolve => { resolveDraft = resolve })
  vi.mocked(readSessionDraft).mockImplementation(async (_target, id) => id === created.id ? pendingDraft : emptyDraft)
  const root = element(), active = ref(true)
  const app = renderer.createApp({ render: () => h(NodeSessionsPanel, { ...target, mobile, active: active.value }) })
  app.mount(root); unmount = () => app.unmount()
  await flush()
  expect(focus).not.toHaveBeenCalled()

  const add = walk(root).find(node => node.type === 'button' && node.children.some(child => child.text === '＋ 新建会话'))!
  ;(add.props.onClick as () => void)()
  await flush()
  const pendingTextarea = walk(root).find(node => node.type === 'textarea')
  expect(pendingTextarea?.props.disabled).toBe(true)
  expect(focus).not.toHaveBeenCalled()

  resolveDraft(emptyDraft)
  await flush()
  const textarea = walk(root).find(node => node.type === 'textarea')
  expect(textarea).toBeDefined()
  expect(textarea?.props.disabled).toBe(false)
  expect(focus).toHaveBeenCalledExactlyOnceWith({ preventScroll: true })
  expect(focus.mock.contexts[0]).toBe(textarea)

  active.value = false; await flush()
  active.value = true; await flush()
  expect(focus).toHaveBeenCalledTimes(1)
})

test.each([false, true])('copy opens an independent session (source archived: %s)', async archived => {
  vi.stubGlobal('window', { addEventListener: vi.fn(), removeEventListener: vi.fn() })
  vi.stubGlobal('document', { visibilityState: 'visible', hasFocus: () => true,
    querySelector: () => null, addEventListener: vi.fn(), removeEventListener: vi.fn() })
  const storage = { getItem: () => 'source', setItem: vi.fn() }
  vi.stubGlobal('localStorage', storage)
  const source = { ...base, id: 'source', archived }
  const copy = { ...base, id: 'copy', title: `${source.title}（副本）` }
  const sessions = [source]
  vi.mocked(listNodeSessions).mockImplementation(async () => ({ sessions }))
  vi.mocked(copyNodeSession).mockImplementation(async () => { sessions.push(copy); return copy })
  vi.mocked(readSessionLive).mockResolvedValue(idle)
  vi.mocked(readSessionHistory).mockResolvedValue([])
  const root = element()
  const app = renderer.createApp(NodeSessionsPanel, { ...target })
  app.mount(root); unmount = () => app.unmount()
  await flush()

  const toolbar = walk(root).find(node => node.props.class === 'sessions-toolbar')!
  expect(walk(toolbar).some(node => node.text === source.title)).toBe(false)
  const buttons = walk(root).filter(node => node.type === 'button')
  const label = (node: Element) => node.text || node.children.map(child => child.text).join('')
  const archive = buttons.findIndex(node => label(node) === (archived ? '恢复' : '归档'))
  expect(archive).toBeGreaterThan(-1)
  expect(label(buttons[archive + 1]!)).toBe('复制会话')
  const click = buttons[archive + 1]!.props.onClick as () => void
  click(); click(); await flush()
  expect(copyNodeSession).toHaveBeenCalledExactlyOnceWith(target, source.id)
  expect(walk(root).find(node => node.props['aria-current'] === 'true')?.props['aria-label']).toBe(copy.title)
  expect(storage.setItem).toHaveBeenLastCalledWith(expect.any(String), copy.id)
  expect(readSessionHistory).toHaveBeenLastCalledWith(target, copy.id, expect.any(AbortSignal))
  expect(focus).not.toHaveBeenCalled()
})

test('branch button on a message copies up to that message, opens the new session, and focuses composer', async () => {
  vi.stubGlobal('window', { addEventListener: vi.fn(), removeEventListener: vi.fn() })
  vi.stubGlobal('document', { visibilityState: 'visible', hasFocus: () => true,
    querySelector: () => null, addEventListener: vi.fn(), removeEventListener: vi.fn() })
  const storage = { getItem: () => 'source', setItem: vi.fn() }
  vi.stubGlobal('localStorage', storage)
  const source = { ...base, id: 'source', title: '原始会话' }
  const branched = { ...base, id: 'branch-1', title: '原始会话（分支）' }
  let sessions = [source]
  vi.mocked(listNodeSessions).mockImplementation(async () => ({ sessions: [...sessions] }))
  vi.mocked(copyNodeSession).mockImplementation(async () => { sessions = [branched, ...sessions]; return branched })
  vi.mocked(readSessionLive).mockResolvedValue(idle)
  vi.mocked(readSessionHistory).mockResolvedValue([
    { id: 'user-1', role: 'user', parts: [{ type: 'text', text: 'first question' }] },
    { id: 'assistant-1', role: 'assistant', parts: [{ type: 'text', text: 'first answer' }] },
  ])
  const root = element()
  const app = renderer.createApp(NodeSessionsPanel, { ...target, nodeType: 'agent_node' })
  app.mount(root); unmount = () => app.unmount()
  await flush()

  const branchButtons = walk(root).filter(node => node.props['aria-label'] === t('memory.branchSession'))
  expect(branchButtons).toHaveLength(2)
  ;(branchButtons[1]!.props.onClick as (event: object) => void)({ stopPropagation() {} })
  await flush()

  expect(copyNodeSession).toHaveBeenCalledExactlyOnceWith(target, source.id, 'assistant-1')
  expect(walk(root).find(node => node.props['aria-current'] === 'true')?.props['aria-label']).toBe(branched.title)
  expect(storage.setItem).toHaveBeenLastCalledWith(expect.any(String), branched.id)
  expect(focus).toHaveBeenCalledExactlyOnceWith({ preventScroll: true })
})

test('double-click renames the chosen desktop session inline without a toolbar command', async () => {
  vi.stubGlobal('window', { addEventListener: vi.fn(), removeEventListener: vi.fn() })
  vi.stubGlobal('document', { visibilityState: 'visible', hasFocus: () => true,
    querySelector: () => null, addEventListener: vi.fn(), removeEventListener: vi.fn() })
  const other = { ...base, id: 'other', title: '待重命名' }
  vi.mocked(listNodeSessions).mockResolvedValue({ sessions: [base, other] })
  vi.mocked(updateNodeSession).mockResolvedValue({ ...other, title: '修改后的会话' })
  vi.mocked(readSessionLive).mockResolvedValue(idle)
  vi.mocked(readSessionHistory).mockResolvedValue([])
  const root = element()
  const app = renderer.createApp(NodeSessionsPanel, target)
  app.mount(root); unmount = () => app.unmount()
  await flush()

  expect(walk(root).some(el => el.type === 'button' && el.children.some(child => child.text === '重命名'))).toBe(false)
  const row = walk(root).find(el => el.props['aria-label'] === other.title)!
  ;(row.props.onDblclick as (event: Event) => void)(new Event('dblclick'))
  await flush()
  const input = walk(root).find(el => el.props['aria-label'] === '会话名称')!
  expect(input.props.value).toBe(other.title)
  ;(input.props.onInput as (event: { target: { value: string } }) => void)({ target: { value: ' 修改后的会话 ' } })
  await nextTick()
  ;(input.parent!.props.onSubmit as (event: Event) => void)(new Event('submit'))
  await flush()
  expect(updateNodeSession).toHaveBeenCalledExactlyOnceWith(target, other.id, { title: '修改后的会话' })
  expect(walk(root).find(el => el.props['aria-current'] === 'true')?.props['aria-label']).toBe('修改后的会话')
})

test.each([
  { mobile: false, kind: 'assistant' },
  { mobile: false, kind: 'turn' },
  { mobile: true, kind: 'assistant' },
  { mobile: true, kind: 'turn' },
])('independent session routes $kind deletion (mobile: $mobile)', async ({ mobile, kind }) => {
  vi.useFakeTimers()
  const confirm = vi.fn(() => false)
  vi.stubGlobal('window', { confirm, addEventListener: vi.fn(), removeEventListener: vi.fn() })
  vi.stubGlobal('document', { visibilityState: 'visible', hasFocus: () => true,
    querySelector: () => null, addEventListener: vi.fn(), removeEventListener: vi.fn() })
  vi.stubGlobal('localStorage', { getItem: () => 'independent', setItem: vi.fn() })
  vi.mocked(listNodeSessions).mockResolvedValue({ sessions: [{ ...base, id: 'independent' }] })
  vi.mocked(readSessionLive).mockResolvedValue(idle)
  vi.mocked(readSessionHistory).mockResolvedValue([
    { id: 'user-1', role: 'user', parts: [{ type: 'text', text: 'question' }] },
    { id: 'assistant-1', role: 'assistant', parts: [{ type: 'text', text: 'answer' }] },
  ])
  const ids = kind === 'turn' ? ['user-1', 'assistant-1'] : [`${kind}-1`]
  vi.mocked(deleteSessionHistory).mockResolvedValue({ ok: true, deleted: ids.length, message_ids: ids })
  const root = element()
  const app = renderer.createApp(NodeSessionsPanel, { ...target, nodeType: 'agent_node', mobile })
  app.mount(root); unmount = () => app.unmount()
  await flush()
  if (mobile) {
    const row = walk(root).find(node => node.props['aria-label'] === base.title)!
    ;(row.props.onClick as () => void)()
    await flush()
  }
  const single = walk(root).filter(node => node.props['aria-label'] === t('memory.deleteMessage'))
  const turn = walk(root).filter(node => node.props['aria-label'] === t('memory.deleteTurn'))
  expect(single).toHaveLength(1)
  expect(turn).toHaveLength(1)
  expect(walk(root).some(node => typeof node.props['data-turn-key'] === 'string')).toBe(true)
  const button = kind === 'turn' ? turn[0]! : single[0]!
  const click = () => (button.props.onClick as (event: object) => void)({ stopPropagation() {} })
  click(); await flush()
  expect(deleteSessionHistory).not.toHaveBeenCalled()
  confirm.mockReturnValue(true)
  click(); await flush()
  expect(deleteSessionHistory).toHaveBeenCalledExactlyOnceWith(target, 'independent', kind === 'turn'
    ? { kind: 'turn', user_message_id: 'user-1' }
    : { kind: 'messages', message_ids: ids })
})

test('mobile selects a session explicitly and shares running, persisted and read state with desktop', async () => {
  vi.useFakeTimers()
  vi.stubGlobal('window', { addEventListener: vi.fn(), removeEventListener: vi.fn(),
    matchMedia: () => ({ matches: true }), localStorage: { length: 0, setItem: vi.fn(), removeItem: vi.fn() } })
  vi.stubGlobal('document', { visibilityState: 'visible', hasFocus: () => true,
    querySelector: () => null, addEventListener: vi.fn(), removeEventListener: vi.fn() })
  vi.stubGlobal('localStorage', { getItem: () => 'default', setItem: vi.fn() })
  const completion = 'b'.repeat(32)
  const cursor = { generation: 'mobile-rendered', sequence: 1 }
  let working: NodeSession = { ...base, id: 'working', title: 'Working task', processing: true }
  vi.mocked(listNodeSessions).mockImplementation(async () => ({ sessions: [base, working] }))
  vi.mocked(readSessionLive).mockImplementation(async () => ({ ...idle, history_version: 'saved', unread_completion_id: completion }))
  let finishHistory!: (messages: []) => void
  vi.mocked(readSessionHistory).mockImplementation(() => new Promise(resolve => { finishHistory = resolve }))
  vi.mocked(acknowledgeSessionCompletion).mockImplementation(async () => {
    working = { ...working, unread_completion_id: null }
    return { ok: true, read_completion_cursor: cursor }
  })
  const root = element()
  const app = renderer.createApp(NodeSessionsPanel, { ...target, mobile: true, nodeType: 'agent_node' })
  const panel = app.mount(root) as unknown as { backToList(): boolean; selectedSessionTitle: string; toggleSessionActions(): boolean; sessionActionsOpen: boolean }
  unmount = () => app.unmount()
  const indicator = (name: string) => walk(root).some(node => node.props.class === name)
  const event = () => vi.mocked(subscribeAppEvents).mock.calls[0]![0]({
    event: 'work_persisted_alert', graph_id: 'g', node_instance_id: 'n', session_id: working.id,
  })
  await flush()
  expect(indicator('session-spinner')).toBe(true)
  expect(walk(root).some(node => (node.text || '').includes('转圈表示'))).toBe(false)
  expect(indicator('session-status')).toBe(false)
  expect(readSessionLive).not.toHaveBeenCalled()
  expect(readSessionHistory).not.toHaveBeenCalled()
  expect(acknowledgeSessionCompletion).not.toHaveBeenCalled()
  expect(panel.backToList()).toBe(false)
  expect(panel.selectedSessionTitle).toBe('')
  expect(panel.toggleSessionActions()).toBe(false)

  working = { ...working, processing: false, unread_completion_id: completion }
  notifyWorkAlertGraphEvent({ event: 'work_persisted_alert', alert_id: 'mobile-rendered',
    graph_id: 'g', node_instance_id: 'n', session_id: working.id, completion_cursor: cursor })
  event(); await flush()
  expect(indicator('session-unread-dot')).toBe(true)
  expect(readSessionHistory).not.toHaveBeenCalled()
  const row = walk(root).find(node => String(node.props['aria-label']).startsWith('Working task'))!
  ;(row.props.onClick as () => void)()
  await flush()
  expect(readSessionHistory).toHaveBeenCalledExactlyOnceWith(target, 'working', expect.any(AbortSignal))
  expect(panel.selectedSessionTitle).toBe('Working task')
  expect(indicator('session-title')).toBe(false)
  expect(indicator('sessions-toolbar')).toBe(false)
  expect(walk(root).some(node => node.props['aria-label'] === '返回会话列表')).toBe(false)
  expect(panel.toggleSessionActions()).toBe(true)
  await flush()
  expect(indicator('sessions-toolbar')).toBe(true)
  const actions = walk(root).filter(node => ['沉淀到知识库', '重命名', '归档', '复制会话'].includes(node.text || ''))
  expect(actions.map(node => node.text)).toEqual(['沉淀到知识库', '重命名', '归档'])
  expect(panel.toggleSessionActions()).toBe(true)
  await flush()
  expect(indicator('sessions-toolbar')).toBe(false)
  expect(acknowledgeSessionCompletion).not.toHaveBeenCalled()
  expect(useWorkAlerts().alerts.value.map(alert => alert.id)).toEqual(['mobile-rendered'])
  finishHistory([]); await flush()
  expect(acknowledgeSessionCompletion).toHaveBeenCalledExactlyOnceWith(target, 'working', completion, expect.any(AbortSignal))
  expect(useWorkAlerts().alerts.value).toHaveLength(0)

  working = { ...working, title: 'Updated session title' }
  event(); await flush()
  expect(panel.selectedSessionTitle).toBe('Updated session title')

  panel.toggleSessionActions()
  expect(panel.sessionActionsOpen).toBe(true)
  expect(panel.backToList()).toBe(true)
  await flush()
  expect(panel.sessionActionsOpen).toBe(false)
  expect(panel.selectedSessionTitle).toBe('')
  expect(indicator('session-unread-dot')).toBe(false)
  vi.mocked(readSessionHistory).mockClear()
  event(); await flush()
  await vi.advanceTimersByTimeAsync(2000)
  expect(readSessionHistory).not.toHaveBeenCalled()
  expect(panel.backToList()).toBe(false)
})

test('dragging preserves selection, deposit targets it, and archive cleanup requires confirmation', async () => {
  vi.useFakeTimers()
  const confirm = vi.fn().mockReturnValueOnce(false).mockReturnValueOnce(true)
  vi.stubGlobal('window', { confirm, addEventListener: vi.fn(), removeEventListener: vi.fn() })
  vi.stubGlobal('document', { visibilityState: 'visible', hasFocus: () => true,
    querySelector: () => null, addEventListener: vi.fn(), removeEventListener: vi.fn() })
  const second = { ...base, id: 'second', title: '第二段' }
  const archived = { ...base, id: 'archived', title: '已结束', archived: true }
  let rows = [base, second, archived]
  vi.mocked(listNodeSessions).mockImplementation(async () => ({ sessions: [...rows] }))
  vi.mocked(readSessionHistory).mockResolvedValue([])
  vi.mocked(readSessionLive).mockResolvedValue(idle)
  vi.mocked(moveNodeSession).mockImplementation(async () => { rows = [second, base, archived]; return { ok: true } })
  vi.mocked(loadKnowledgeOptions).mockRejectedValueOnce(new Error('暂时不可用')).mockResolvedValue({
    options: ['当前节点库', '项目笔记'].map((label, index) => ({
      value: `library-${index}`, label, kind: 'knowledge', description: '', effective: 'next_agent_run',
    })),
  })
  vi.mocked(depositNodeSession).mockRejectedValueOnce(new Error('保存失败'))
    .mockResolvedValueOnce({ saved_messages: 2, skipped_messages: 0 })
  vi.mocked(clearArchivedSessions).mockImplementation(async () => { rows = [second, base]; return { ok: true } })
  const root = element()
  const app = renderer.createApp({ render: () => h(NodeSessionsPanel, target) })
  app.mount(root); unmount = () => app.unmount()
  await flush()
  const row = (title: string) => walk(root).find(item => item.props['aria-label'] === title)!
  function trigger(node: Element, key: string, event: object = {}) {
    (node.props[key] as (event: object) => void)(event)
  }
  function click(text: string) {
    const button = walk(root).find(item => item.props.onClick &&
      (item.text === text || item.children.some(child => child.text === text)))!
    trigger(button, 'onClick', { stopPropagation() {} })
  }
  click(second.title); await flush()
  trigger(row(second.title).parent!, 'onDragstart', { dataTransfer: { setData: vi.fn() } })
  trigger(row(base.title).parent!, 'onDrop', { clientY: 1, currentTarget: { getBoundingClientRect: () => ({ top: 0, height: 20 }) },
    preventDefault() {}, stopPropagation() {} })
  await flush()
  expect(moveNodeSession).toHaveBeenCalledExactlyOnceWith(target, second.id, base.id, 'before')
  expect(walk(root).filter(item => item.props.class === 'session-row').map(item => item.props['aria-label']))
    .toEqual([second.title, base.title, archived.title])
  expect(row(second.title).props['aria-current']).toBe('true')
  expect(loadKnowledgeOptions).not.toHaveBeenCalled()
  click('沉淀到知识库'); await flush()
  expect(depositNodeSession).not.toHaveBeenCalled()
  expect(walk(root).find(item => item.props.role === 'alert')?.text).toContain('暂时不可用')
  click('重试'); await flush()
  expect(walk(root).filter(item => item.type === 'option').map(item => item.text))
    .toEqual(['请选择知识库', '当前节点库', '项目笔记'])
  const form = () => walk(root).find(item => item.type === 'form')!
  const submit = () => trigger(form(), 'onSubmit', { preventDefault() {} })
  const choose = (value: string) => trigger(walk(root).find(item => item.type === 'select')!, 'onChange', { target: { value } })
  submit(); await flush()
  expect(depositNodeSession).not.toHaveBeenCalled()
  choose('library-0'); await flush()
  click('取消'); await flush()
  expect(depositNodeSession).not.toHaveBeenCalled()
  expect(form()).toBeUndefined()
  click('沉淀到知识库'); await flush()
  choose('library-1'); await flush()
  submit(); submit(); await flush()
  expect(depositNodeSession).toHaveBeenCalledExactlyOnceWith(target, second.id, 'library-1')
  expect(walk(root).find(item => item.props.role === 'alert')?.text).toBe('保存失败')
  submit(); await flush()
  expect(depositNodeSession).toHaveBeenLastCalledWith(target, second.id, 'library-1')
  expect(form()).toBeUndefined()
  expect(walk(root).some(item => item.text === '已向「项目笔记」新增 2 条消息。')).toBe(true)
  click(archived.title); await flush()
  click('清除全部归档'); await flush()
  expect(clearArchivedSessions).not.toHaveBeenCalled()
  click('清除全部归档'); await flush()
  expect(clearArchivedSessions).toHaveBeenCalledExactlyOnceWith(target, [archived.id])
  expect(row(archived.title)).toBeUndefined()
  expect(row(second.title).props['aria-current']).toBe('true')
})

test('the background row spins, then shows a blue dot until its history is loaded in the foreground', async () => {
  vi.useFakeTimers()
  let focused = false
  const addWindowListener = vi.fn()
  vi.stubGlobal('window', { addEventListener: addWindowListener, removeEventListener: vi.fn() })
  vi.stubGlobal('document', { querySelector: () => null, visibilityState: 'visible', hasFocus: () => focused,
    addEventListener: vi.fn(), removeEventListener: vi.fn() })
  const completionId = 'a'.repeat(32)
  let other: NodeSession = { ...base, id: 'other', title: '后台任务', processing: true }
  let listed = false
  vi.mocked(listNodeSessions).mockImplementation(async () => ({ sessions: listed ? [base, other] : [base] }))
  vi.mocked(readSessionLive).mockImplementation(async (_target, id) => id === other.id
    ? { ...idle, history_version: 'finished', unread_completion_id: other.unread_completion_id } : idle)
  let finishHistory!: (value: []) => void
  vi.mocked(readSessionHistory).mockImplementation(async (_target, id) => id === other.id
    ? new Promise(resolve => { finishHistory = resolve }) : [])
  vi.mocked(acknowledgeSessionCompletion).mockImplementation(async () => {
    other = { ...other, unread_completion_id: null }
    return { ok: true, read_completion_cursor: null }
  })
  const root = element(), active = ref(true)
  const app = renderer.createApp({ render: () => h(NodeSessionsPanel, { ...target, active: active.value }) })
  app.mount(root)
  unmount = () => app.unmount()
  const row = (label: string) => walk(root).find(node => node.props['aria-label'] === label)!
  const indicator = (label: string, kind: string) => walk(row(label)).some(node => node.props.class === kind)
  const event = (name: string) => vi.mocked(subscribeAppEvents).mock.calls[0]![0]({
    event: name, graph_id: 'g', node_instance_id: 'n', session_id: other.id,
  })

  await flush()
  expect(row('后台任务 · 正在处理中')).toBeUndefined()
  listed = true
  event('node_session_enqueued'); await flush()
  expect(indicator('后台任务 · 正在处理中', 'session-spinner')).toBe(true)
  expect(row('当前会话').props['aria-current']).toBe('true')
  other = { ...other, processing: false, unread_completion_id: completionId }
  event('executor_task_finished'); await flush()
  expect(indicator('后台任务 · 已落盘未阅读', 'session-unread-dot')).toBe(true)
  expect(row('当前会话').props['aria-current']).toBe('true')
  const select = row('后台任务 · 已落盘未阅读').props.onClick as () => void
  select()
  await flush()
  expect(acknowledgeSessionCompletion).not.toHaveBeenCalled()
  finishHistory([]); await flush()
  expect(acknowledgeSessionCompletion).not.toHaveBeenCalled()
  expect(indicator('后台任务 · 已落盘未阅读', 'session-unread-dot')).toBe(true)
  active.value = false; await flush()
  focused = true
  for (const [name, listener] of addWindowListener.mock.calls) if (name === 'focus') listener()
  await flush()
  expect(acknowledgeSessionCompletion).not.toHaveBeenCalled()
  active.value = true; await flush()
  expect(acknowledgeSessionCompletion).toHaveBeenCalledExactlyOnceWith(target, other.id, completionId, expect.any(AbortSignal))
  expect(indicator('后台任务', 'session-unread-dot')).toBe(false)
})

test('passively loading a completed reply in the focused session keeps the blue dot', async () => {
  vi.useFakeTimers()
  vi.stubGlobal('window', { addEventListener: vi.fn(), removeEventListener: vi.fn() })
  vi.stubGlobal('document', { visibilityState: 'visible', hasFocus: () => true,
    querySelector: () => null, addEventListener: vi.fn(), removeEventListener: vi.fn() })
  const completion = 'c'.repeat(32)
  let session: NodeSession = { ...base, processing: true }
  vi.mocked(listNodeSessions).mockImplementation(async () => ({ sessions: [session] }))
  vi.mocked(readSessionLive).mockImplementation(async () => ({ ...idle,
    history_version: session.processing ? 'empty' : 'saved', unread_completion_id: session.unread_completion_id }))
  vi.mocked(readSessionHistory).mockResolvedValue([])
  vi.mocked(acknowledgeSessionCompletion).mockImplementation(async () => {
    session = { ...session, unread_completion_id: null }
    return { ok: true, read_completion_cursor: null }
  })
  const root = element()
  const app = renderer.createApp(NodeSessionsPanel, target)
  app.mount(root); unmount = () => app.unmount()
  await flush()

  session = { ...session, processing: false, unread_completion_id: completion }
  const event = { event: 'work_persisted_alert', graph_id: 'g', node_instance_id: 'n', session_id: session.id }
  for (const [listener] of vi.mocked(subscribeAppEvents).mock.calls) listener(event)
  await flush()
  await vi.advanceTimersByTimeAsync(1200)
  const hasDot = () => walk(root).some(node => node.props.class === 'session-unread-dot')
  expect(readSessionHistory).toHaveBeenCalledTimes(2)
  expect(acknowledgeSessionCompletion).not.toHaveBeenCalled()
  expect(hasDot()).toBe(true)

  const feed = walk(root).find(node => node.props.class === 'session-scroll-area')!
  ;(feed.props.onPointerdownCapture as () => void)()
  await flush()
  expect(acknowledgeSessionCompletion).toHaveBeenCalledExactlyOnceWith(target, session.id, completion, expect.any(AbortSignal))
  expect(hasDot()).toBe(false)
})
