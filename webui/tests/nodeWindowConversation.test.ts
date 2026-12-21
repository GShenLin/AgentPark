import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { computed, createRenderer, defineComponent, h, nextTick, onMounted, onBeforeUnmount, provide, ref } from 'vue'
import NodeCardItem from '../src/components/agent-board/NodeCardItem.vue'
import NodeWindowPinButton from '../src/components/NodeWindowPinButton.vue'
import NodeSessionsPanel from '../src/components/NodeSessionsPanel.vue'
import { createNodeSession, listNodeSessions, readSessionDraft, readSessionHistory, readSessionLive, saveSessionDraft, sendSessionDraft,
  stopSessionTurn, updateNodeSession, type NodeSession, type SessionDraftSnapshot } from '../src/nodeSessionsApi'
import MemoryMessageParts from '../src/components/MemoryMessageParts.vue'
import MobileMessageText from '../src/mobile/MobileMessageText.vue'
import MemoryLiveMessage from '../src/components/MemoryLiveMessage.vue'
import MemoryResourcePart from '../src/components/MemoryResourcePart.vue'
import MessageComposer from '../src/components/MessageComposer.vue'
import GroupEventAttachments from '../src/groups/GroupEventAttachments.vue'
import FileOpenLink from '../src/components/FileOpenLink.vue'
import MemoryFilePreview from '../src/components/MemoryFilePreview.vue'
import { memoryFileContextKey, memoryFilePreviewKey, type MemoryFilePreviewController } from '../src/composables/useMemoryFilePreview'
import { AgentBoardKey, type AgentBoardContext, type NodeCard } from '../src/components/agent-board/context'
import { workspaceVoiceKey, type WorkspaceVoice } from '../src/voice/workspaceVoice'
import { createVoiceComposers } from '../src/voice/voiceComposer'

vi.mock('../src/composables/useNodeUnread', () => ({ useNodeUnread: () => ({ receipt: () => '', acknowledge: vi.fn() }) }))
vi.mock('../src/i18n', async importOriginal => ({
  ...await importOriginal<typeof import('../src/i18n')>(),
  t: (key: string) => key,
}))
vi.mock('../src/components/MemoryFileDiffDialog.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/ImageLightbox.vue', () => ({ default: {
  props: { open: Boolean, src: String, alt: String, fileName: String },
  emits: ['close'],
  render() {
    return this.open ? h('section', { class: 'image-lightbox-test', 'data-src': this.src,
      'data-file-name': this.fileName, onClose: () => this.$emit('close') }) : null
  },
} }))
vi.mock('../src/components/ExpandableTextarea.vue', async () => {
  const { h } = await import('vue')
  return { default: { props: ['modelValue'], emits: ['update:modelValue'],
    render() { return h('textarea', { value: this.modelValue, onInput: (value: string) => this.$emit('update:modelValue', value) }) },
  } }
})
vi.mock('../src/nodeSessionsApi', () => ({ copyNodeSession: vi.fn(), createNodeSession: vi.fn(), listNodeSessions: vi.fn(), updateNodeSession: vi.fn(), stopSessionTurn: vi.fn(),
  readSessionLive: vi.fn(), readSessionHistory: vi.fn(async () => []), acknowledgeSessionCompletion: vi.fn(),
  readSessionDraft: vi.fn(), saveSessionDraft: vi.fn(), sendSessionDraft: vi.fn(),
}))
vi.mock('../src/queuedMessagesApi', async importOriginal => ({
  ...await importOriginal<typeof import('../src/queuedMessagesApi')>(),
  readMessageQueue: vi.fn(async () => ({ items: [] })),
}))
const processApi = vi.hoisted(() => ({
  getHarnessProcess: vi.fn(),
  listGraphHarnessProcesses: vi.fn(),
  controlHarnessProcess: vi.fn(),
}))
vi.mock('../src/harnessApi', () => ({ ...processApi, harnessNodeTypes: new Set(['codex_node']) }))

type Element = { type: string; children: Element[]; parent: Element | null; props: Record<string, any>; text: string }
const element = (type: string): Element => ({ type, children: [], parent: null, props: {}, text: '' })
let teleportTarget: Element
const renderer = createRenderer<Element, Element>({
  createElement: element, createText: text => ({ ...element('#text'), text }), createComment: () => element('#comment'),
  setText: (node, text) => { node.text = text }, setElementText: (node, text) => { node.text = text; node.children = [] },
  parentNode: node => node.parent, nextSibling: node => node.parent?.children[node.parent.children.indexOf(node) + 1] || null,
  patchProp: (node, key, _old, value) => { node.props[key] = value },
  querySelector: selector => selector === 'body' ? teleportTarget : null,
  insert(node, parent, anchor) {
    if (node.parent) node.parent.children.splice(node.parent.children.indexOf(node), 1)
    const index = anchor ? parent.children.indexOf(anchor) : -1
    parent.children.splice(index < 0 ? parent.children.length : index, 0, node); node.parent = parent
  },
  remove(node) { if (node.parent) node.parent.children.splice(node.parent.children.indexOf(node), 1); node.parent = null },
})
const disposers: (() => void)[] = []
const sessionDefaults = { created_at: '', archived: false, title_source: null, processing: false,
  unread_completion_id: null, read_completion_cursor: null } satisfies Omit<NodeSession, 'id' | 'title'>
beforeEach(() => {
  teleportTarget = element('body')
  vi.mocked(readSessionDraft).mockResolvedValue({ revision: null, draft: { text: '', attachments: [], skills: [] } })
  vi.mocked(readSessionLive).mockResolvedValue({ history_version: 'empty', unread_completion_id: null, active_turn_id: '', node_state: 'idle', live_message: '', thinking_message: '', activity_blocks: [] })
  vi.stubGlobal('document', { querySelector: () => null, visibilityState: 'visible', hasFocus: () => true, addEventListener: vi.fn(), removeEventListener: vi.fn() })
  vi.stubGlobal('window', { location: { origin: 'http://127.0.0.1:8788' }, alert: vi.fn(), innerWidth: 900, innerHeight: 700,
    addEventListener: vi.fn(), removeEventListener: vi.fn(),
  })
  vi.stubGlobal('localStorage', { getItem: () => null, setItem: vi.fn(), removeItem: vi.fn() })
})
afterEach(() => { disposers.splice(0).forEach(dispose => dispose()); vi.unstubAllGlobals() })
const walk = (node: Element): Element[] => [node, ...node.children.flatMap(walk)]

test('image file citations use the same lightbox as chat attachments with the owning file URL', async () => {
  const root = element('root')
  const close = vi.fn()
  const preview = {
    path: ref('D:/Docs/引用图片.png'), location: ref(undefined), content: ref(''), loading: ref(false),
    kind: ref('image' as const), error: ref(''), rawHref: ref('/api/files/raw?path=photo.png&graph_id=g&node_id=n'),
    downloadHref: ref(''), canOpenContainingFolder: computed(() => false),
    openingContainingFolder: ref(false), containingFolderError: ref(''), openContainingFolder: vi.fn(),
    getContext: () => ({ graphId: 'g', nodeId: 'n' }), open: vi.fn(), close, navigate: vi.fn(), mediaFailed: vi.fn(),
  } satisfies MemoryFilePreviewController
  const app = renderer.createApp({ render: () => h(MemoryFilePreview, { preview }) })
  app.mount(root); disposers.push(() => app.unmount())
  const image = walk(root).find(node => node.props.class === 'image-lightbox-test')!
  expect(image.props['data-src']).toBe(preview.rawHref.value)
  expect(image.props['data-file-name']).toBe('引用图片.png')
  expect(walk(teleportTarget).some(node => node.props.class === 'file-preview')).toBe(false)
  image.props.onClose()
  expect(close).toHaveBeenCalledOnce()
})

test('file preview scrolls to the rendered source row and highlights the cited range', async () => {
  const root = element('root')
  const scroll = vi.fn()
  const preview = {
    path: ref('D:/Docs/readme.md'), location: ref<{ line: number; endLine?: number }>({ line: 3, endLine: 4 }),
    content: ref(''), loading: ref(true), kind: ref('text' as const), error: ref(''), rawHref: ref(''), downloadHref: ref(''),
    canOpenContainingFolder: computed(() => false), openingContainingFolder: ref(false), containingFolderError: ref(''),
    openContainingFolder: vi.fn(),
    getContext: () => null, open: vi.fn(), close: vi.fn(), navigate: vi.fn(), mediaFailed: vi.fn(),
  } satisfies MemoryFilePreviewController
  vi.stubGlobal('HTMLElement', class {})
  vi.stubGlobal('document', { querySelectorAll: () => [], activeElement: null })
  const app = renderer.createApp({ render: () => h(MemoryFilePreview, { preview }) })
  app.mount(root); disposers.push(() => app.unmount())
  const body = walk(teleportTarget).find(node => node.props.class === 'file-preview-body')!
  const panel = walk(teleportTarget).find(node => node.props.role === 'dialog')!
  Object.assign(panel, { contains: () => false, focus: vi.fn(), closest: () => null })
  Object.assign(body, {
    querySelector: (selector: string) => {
      const row = walk(body).find(node => `[data-line="${node.props['data-line']}"]` === selector)
      return row ? { scrollIntoView: (options: ScrollIntoViewOptions) => scroll(row.props['data-line'], options) } : null
    },
  })

  preview.content.value = '# Title\r\n\r\nthird\r\nfourth\r\nfifth'
  preview.loading.value = false
  await nextTick()
  expect(scroll).toHaveBeenLastCalledWith(3, { block: 'center', inline: 'nearest' })
  expect(walk(body).filter(node => node.props.class?.includes('is-target')).map(node => node.props['data-line'])).toEqual([3, 4])

  preview.location.value = { line: 5 }
  await nextTick()
  expect(scroll).toHaveBeenLastCalledWith(5, { block: 'center', inline: 'nearest' })
  expect(walk(body).filter(node => node.props.class?.includes('is-target')).map(node => node.props['data-line'])).toEqual([5])

  preview.location.value = { line: 100 }
  await nextTick()
  expect(scroll).toHaveBeenCalledTimes(2)
  expect(walk(body).find(node => node.props.role === 'status')?.text).toBe('memory.file.lineOutsidePreview')
})
test.each([false, true])('opens the reported session instead of the last opened one (mobile: %s)', async mobile => {
  const root = element('root')
  const request = ref({ id: 'first' })
  const stored = { getItem: vi.fn((key: string) => key.startsWith('agentpark:last-session:') ? 'default' : null), setItem: vi.fn() }
  vi.stubGlobal('localStorage', stored)
  const sessions = [
    { ...sessionDefaults, id: 'default', title: '新会话' },
    { ...sessionDefaults, id: 'first', title: '第一段会话' },
  ]
  vi.mocked(listNodeSessions).mockResolvedValueOnce({ sessions }).mockResolvedValueOnce({ sessions: [
    ...sessions, { ...sessionDefaults, id: 'second', title: '第二段会话', archived: true },
  ] }).mockResolvedValueOnce({ sessions })
  const app = renderer.createApp({ render: () => h(NodeSessionsPanel, { graphId: 'g', nodeId: 'n', mobile, sessionRequest: request.value }) })
  app.mount(root); disposers.push(() => app.unmount())
  const history = vi.mocked(readSessionHistory)
  history.mockClear()
  const target = { graphId: 'g', nodeId: 'n' }
  await nextTick(); await nextTick()
  expect(history).toHaveBeenCalledWith(target, 'first', expect.any(AbortSignal))
  request.value = { id: 'second' }
  await nextTick(); await nextTick()
  expect(history).toHaveBeenLastCalledWith(target, 'second', expect.any(AbortSignal))
  request.value = { id: 'deleted' }
  await nextTick(); await nextTick()
  expect(walk(root).find(node => node.props.role === 'alert')?.children[0]?.text).toContain('落盘结果对应的会话已不可用')
  expect(history.mock.calls.every(call => call[1] === 'first' || call[1] === 'second')).toBe(true)
  expect(stored.setItem).not.toHaveBeenCalled()
})

test('tapping the same mobile agent returns to its list even while a session link is loading', async () => {
  const root = element('root')
  const request = ref<{ id: string | null }>({ id: 'first' })
  const sessions = ['first', 'second'].map(id => ({ ...sessionDefaults, id, title: id }))
  vi.mocked(listNodeSessions).mockResolvedValueOnce({ sessions })
  const app = renderer.createApp({ render: () => h(NodeSessionsPanel, {
    graphId: 'g', nodeId: 'n', mobile: true, sessionRequest: request.value,
  }) })
  app.mount(root); disposers.push(() => app.unmount())
  await nextTick(); await nextTick()
  const hasList = () => walk(root).some(node => node.props['aria-label'] === '会话列表')
  expect(hasList()).toBe(false)

  let finish!: (value: { sessions: NodeSession[] }) => void
  vi.mocked(listNodeSessions).mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
  request.value = { id: 'second' }
  await nextTick()
  vi.mocked(readSessionHistory).mockClear()
  vi.mocked(listNodeSessions).mockResolvedValueOnce({ sessions })
  request.value = { id: null }
  await nextTick(); await nextTick()
  finish({ sessions })
  await nextTick(); await nextTick()
  expect(hasList()).toBe(true)
  expect(readSessionHistory).not.toHaveBeenCalled()

  const row = walk(root).find(node => String(node.props['aria-label']).startsWith('second'))!
  row.props.onClick()
  await nextTick(); await nextTick()
  expect(hasList()).toBe(false)
  vi.mocked(listNodeSessions).mockResolvedValueOnce({ sessions })
  request.value = { id: null }
  await nextTick(); await nextTick()
  expect(hasList()).toBe(true)
})

test.each([
  { before: true, after: true, expected: 'next' },
  { before: true, after: false, expected: 'previous' },
  { before: false, after: false, expected: '新会话' },
])('archiving opens $expected without expanding the archive', async ({ before, after, expected }) => {
  const root = element('root')
  const original = { ...sessionDefaults, id: 'current', title: 'current' }
  const fresh = { ...original, id: 'fresh', title: '新会话' }
  const stored = { getItem: (key: string) => key.startsWith('agentpark:last-session:') ? original.id : null, setItem: vi.fn(), removeItem: vi.fn() }
  vi.stubGlobal('localStorage', stored)
  vi.mocked(createNodeSession).mockReset().mockResolvedValue(fresh)
  vi.mocked(listNodeSessions).mockResolvedValueOnce({ sessions: [
    { ...original, id: 'previous', title: 'previous', archived: !before },
    original, { ...original, id: 'older', title: 'older', archived: true },
    ...(after ? [{ ...original, id: 'next', title: 'next' }] : []),
  ] })
  vi.mocked(updateNodeSession).mockResolvedValueOnce({ ...original, archived: true }).mockResolvedValueOnce(original)
  const app = renderer.createApp({ render: () => h(NodeSessionsPanel, { graphId: 'g', nodeId: 'n' }) })
  app.mount(root); disposers.push(() => app.unmount())
  const flush = async () => { for (let i = 0; i < 6; i++) await nextTick() }
  const click = (text: string) => walk(root).find(node => node.type === 'button'
    && (node.text === text || node.children.some(child => child.text === text)))!.props.onClick({ stopPropagation() {} })
  const selected = () => walk(root).find(node => node.props['aria-current'] === 'true')?.props['aria-label']
  const archiveOpen = () => Boolean(walk(root).find(node => node.type === 'details')?.props.open)
  await flush()
  expect(selected()).toBe('current')
  click('归档'); await flush()
  expect(updateNodeSession).toHaveBeenLastCalledWith({ graphId: 'g', nodeId: 'n' }, original.id, { archived: true })
  expect(selected()).toBe(expected)
  expect(archiveOpen()).toBe(false)
  if (expected === fresh.title) {
    expect(createNodeSession).toHaveBeenCalledExactlyOnceWith({ graphId: 'g', nodeId: 'n' })
    expect(walk(root).some(node => node.type === 'textarea')).toBe(true)
  } else expect(createNodeSession).not.toHaveBeenCalled()
  expect(stored.setItem).toHaveBeenLastCalledWith(expect.any(String), expected === fresh.title ? fresh.id : expected)
  click('current'); await flush()
  expect(archiveOpen()).toBe(true)
  click('恢复'); await flush()
  expect(updateNodeSession).toHaveBeenLastCalledWith({ graphId: 'g', nodeId: 'n' }, original.id, { archived: false })
  expect(selected()).toBe('current')
  expect(archiveOpen()).toBe(false)
})

test('reopened session windows restore drafts and route voice, queue and stop to the selected session', async () => {
  const root = element('root'), shown = ref(true), stored = new Map<string, string>()
  vi.stubGlobal('localStorage', { getItem: (key: string) => stored.get(key) ?? null,
    setItem: (key: string, value: string) => stored.set(key, value), removeItem: (key: string) => stored.delete(key),
  })
  const first = { ...sessionDefaults, id: 'default', title: '第一段' }
  vi.mocked(listNodeSessions).mockResolvedValue({ sessions: [first, { ...first, id: 'second', title: '第二段' }] })
  vi.mocked(readSessionLive).mockImplementation(async (_target, id) => ({ history_version: 'empty', unread_completion_id: null,
    active_turn_id: id === 'second' ? 'turn-2' : '', node_state: id === 'second' ? 'working' : 'idle',
    live_message: '', thinking_message: '', activity_blocks: [],
  }))
  const drafts = new Map<string, SessionDraftSnapshot>()
  vi.mocked(readSessionDraft).mockImplementation(async (_target, id) => drafts.get(id) ?? { revision: null, draft: { text: '', attachments: [], skills: [] } })
  vi.mocked(saveSessionDraft).mockImplementation(async (_target, id, value) => {
    const saved = { ...value, revision: `saved-${id}` }
    drafts.set(id, saved)
    return saved
  })
  vi.mocked(sendSessionDraft).mockImplementation(async (_target, id) => {
    drafts.set(id, { revision: 'sent', draft: { text: '', attachments: [], skills: [] } })
    return { draft_revision: 'sent' }
  })
  const start = vi.fn(), composers = createVoiceComposers()
  const app = renderer.createApp({ setup() {
    provide(workspaceVoiceKey, { start, status: () => null, composers } as unknown as WorkspaceVoice)
    return () => shown.value ? h(NodeSessionsPanel, { graphId: 'g', nodeId: 'Agent', voiceEnabled: true }) : null
  } })
  app.mount(root); disposers.push(() => app.unmount())
  const flush = async () => { for (let i = 0; i < 12; i++) await nextTick() }
  const input = () => walk(root).find(node => node.type === 'textarea')!
  const button = (text: string) => walk(root).find(node => node.type === 'button'
    && (node.text === text || node.children.some(child => child.text === text)))!
  const click = (text: string) => button(text).props.onClick({ stopPropagation() {} })
  const voiceButton = () => walk(root).find(node => node.type === 'button' && node.props['aria-label'] === '呼叫 Agent')!

  await flush()
  const dock = walk(root).find(node => node.type === 'footer' && node.props.class.includes('node-input-dock'))!
  expect(walk(dock)).toContain(input())
  expect(walk(dock)).toContain(voiceButton())
  expect(input().props.placeholder).toBe('nodeUi.inputPlaceholder')
  input().props.onInput('第一段草稿')
  click('第二段'); await flush()
  expect(input().props.value).toBe('')
  expect(input().props.placeholder).toBe('nodeUi.queuePlaceholder')
  input().props.onInput('第二段草稿')
  shown.value = false; await flush()
  shown.value = true; await flush()
  expect(input().props.value).toBe('第二段草稿')
  voiceButton().props.onClick({ stopPropagation() {} })
  expect(start).toHaveBeenCalledExactlyOnceWith('g', 'Agent', 'second')
  expect(composers.read({ base: '', graph: 'g', node: 'Agent', conversationId: 'second' }).text).toBe('第二段草稿')
  click('nodeUi.stop'); await flush()
  expect(stopSessionTurn).toHaveBeenLastCalledWith({ graphId: 'g', nodeId: 'Agent' }, 'second', 'turn-2')
  click('nodeUi.queue'); await flush()
  expect(sendSessionDraft).toHaveBeenLastCalledWith({ graphId: 'g', nodeId: 'Agent' }, 'second', 'saved-second', expect.any(String))
  expect(input().props.value).toBe('')
  click('第一段'); await flush()
  expect(input().props.value).toBe('第一段草稿')
})

test('pin button reads native state, awaits changes and reports failures without a false pinned state', async () => {
  let finish!: (pinned: boolean) => void
  const host = {
    getAlwaysOnTop: vi.fn().mockResolvedValue(true),
    setAlwaysOnTop: vi.fn().mockImplementation(() => new Promise<boolean>(resolve => { finish = resolve })),
  }
  const error = vi.fn(), root = element('root')
  const app = renderer.createApp({ render: () => h(NodeWindowPinButton, { host, onError: error }) })
  app.mount(root); disposers.push(() => app.unmount())
  const button = walk(root).find(node => node.type === 'button')!
  await Promise.resolve(); await nextTick()
  expect(button.props['aria-pressed']).toBe(true)
  expect(button.props.title).toBe('nodeUi.unpinWindow')
  const click = () => button.props.onClick({ stopPropagation() {} })
  click(); click()
  expect(host.setAlwaysOnTop).toHaveBeenCalledExactlyOnceWith(false)
  await nextTick()
  expect(button.props.disabled).toBe(true)
  finish(false)
  await Promise.resolve(); await nextTick()
  expect(button.props['aria-pressed']).toBe(false)
  expect(button.props.title).toBe('nodeUi.pinWindow')
  const failure = new Error('Window is unavailable')
  host.setAlwaysOnTop.mockRejectedValueOnce(failure)
  click()
  await Promise.resolve(); await nextTick()
  expect(error).toHaveBeenCalledExactlyOnceWith(failure)
  expect(button.props['aria-pressed']).toBe(false)
  expect(button.props.disabled).toBe(false)
})

test.each([
  ['desktop and native messages', MemoryMessageParts, { markdownPreview: true, showActions: false }],
  ['mobile messages', MobileMessageText, {}],
  ['desktop and native activity', MemoryLiveMessage, { activityMessage: '[说明](Docs/说明.md)', activityBlocks: [], liveMessage: '', thinkingMessage: '', markdownPreview: true, wordWrap: true, nodeId: 'n', graphId: 'g' }],
  ['resource Open shared by desktop, native and mobile', MemoryResourcePart, { part: { resource: { uri: 'Docs/说明.md', kind: 'doc' } } }],
  ['composer attachments shared by desktop and native', MessageComposer, { attachments: [{ name: '说明', path: 'Docs/说明.md' }], inputText: '', canSend: false, isUploadingFiles: false }],
  ['group attachments shared by desktop and mobile', GroupEventAttachments, { resources: [{ uri: 'Docs/说明.md', name: '说明', kind: 'doc', mime: 'text/markdown', source: 'group' }], nodeId: 'worker', graphId: 'g' }],
  ['standalone file links used by metadata and mobile composer', FileOpenLink, { href: 'Docs/说明.md' }],
] as const)('%s synchronously intercept file links using the same preview owner', async (_name, component, props) => {
  const root = element('root'), opened = vi.fn()
  const app = renderer.createApp({ setup() {
    provide(memoryFilePreviewKey, opened)
    provide(memoryFileContextKey, () => ({ nodeId: 'worker', graphId: 'g' }))
    return () => h(component, {
      message: { id: 'file-link', role: 'assistant', created_at: '', parts: [{ type: 'text', text: '[说明](Docs/说明.md)' }] },
      ...props,
    })
  } })
  app.mount(root); disposers.push(() => app.unmount())
  const clickTarget = walk(root).find(node => node.props.innerHTML && node.props.onClick)
    || walk(root).find(node => node.type === 'a' && node.props.onClick && node.props.download === undefined)!
  const anchor = { getAttribute: () => clickTarget.props.href || 'Docs/%E8%AF%B4%E6%98%8E.md', closest: (selector: string) => selector === 'a' ? anchor : null }
  const event = { target: anchor, defaultPrevented: false, preventDefault() { this.defaultPrevented = true } }
  const pending = clickTarget.props.onClick(event)
  expect(event.defaultPrevented).toBe(true)
  await pending
  expect(opened).toHaveBeenCalledOnce()
  expect(opened.mock.calls[0]?.[0]).toBe('Docs/说明.md')
})

function mountCard(withConversation = true, typeId = 'text_node', detached = true) {
  const pulse = ref<Record<string, number>>({}), liveReply = ref('正在执行'), draft = ref('未发送的草稿'), mounts = vi.fn(), unmounts = vi.fn()
  const trigger = vi.fn(async () => {}), pause = vi.fn(async () => {}), close = vi.fn(), minimize = vi.fn(), remove = vi.fn(async () => {})
  const openConversation = vi.fn(), pointerDown = vi.fn()
  const context = {
    nodeDonePulse: pulse, currentGraphId: ref('graph'), selectedNodeId: ref('Agent'), renamingNodeId: ref(''),
    nodeConfigs: ref({}), nodeNotes: ref({}), dragHoverTargetId: ref(''), suppressClickUntil: ref(0),
    isClockNode: () => false, isClockRunning: () => false, isNodeRunning: () => false, isNodeStopped: () => false,
    isNodeSelected: () => false, isDragging: () => false, isNodeWorking: () => false, itemStyle: () => ({}),
    previewMessage: (text: string) => text, finishNodeRename: vi.fn(),
    triggerNode: trigger, toggleNodeStop: pause, deleteNodeCard: remove,
    onItemClick: openConversation, onItemPointerDown: pointerDown,
  } as unknown as AgentBoardContext
  const Conversation = defineComponent({ setup() {
    onMounted(mounts); onBeforeUnmount(unmounts)
    return () => h('section', [h('p', liveReply.value), h('textarea', { value: draft.value })])
  } })
  const root = element('root')
  const node = { id: 'Agent', name: 'GPT1', typeId, last_message: '普通画布预览' } as NodeCard
  const app = renderer.createApp({ setup() {
    provide(AgentBoardKey, context)
    provide(workspaceVoiceKey, { status: () => null } as unknown as WorkspaceVoice)
    return () => h(NodeCardItem, { node, detached, onClose: close, onMinimize: minimize }, withConversation ? { content: () => h(Conversation) } : undefined)
  } })
  app.mount(root); disposers.push(() => app.unmount())
  return { root, pulse, liveReply, draft, mounts, unmounts, trigger, pause, close, minimize, remove, openConversation, pointerDown }
}

function bubble(target: Element, name: 'onClick' | 'onPointerdown') {
  let stopped = false
  const event = { target, stopPropagation: () => { stopped = true } }
  for (let node: Element | null = target; node && !stopped; node = node.parent) node.props[name]?.(event)
}

test('Harness status, error and blank space open the card; process buttons act without opening or dragging', async () => {
  processApi.listGraphHarnessProcesses.mockResolvedValue({
    graph_id: 'graph',
    processes: [{ harness_id: 'codex', graph_id: 'graph', node_id: 'Agent', state: 'error', error: 'Provider configuration error' }],
  })
  processApi.controlHarnessProcess.mockResolvedValue({
    harness_id: 'codex',
    graph_id: 'graph',
    node_id: 'Agent',
    state: 'ready',
    error: '',
  })
  const c = mountCard(false, 'codex_node', false)
  await nextTick(); await nextTick(); await nextTick()
  const controls = walk(c.root).find(node => node.props.class === 'harness-process-controls')!
  const status = walk(controls).find(node => node.props.role === 'status')!
  const error = walk(controls).find(node => node.props.role === 'alert')!
  for (const target of [controls, status, error]) {
    bubble(target, 'onPointerdown'); bubble(target, 'onClick')
  }
  expect(c.openConversation).toHaveBeenCalledTimes(3)
  expect(c.pointerDown).toHaveBeenCalledTimes(3)
  const start = walk(controls).find(node => node.type === 'button')!
  bubble(start, 'onPointerdown'); bubble(start, 'onClick')
  await nextTick(); await nextTick()
  expect(processApi.controlHarnessProcess).toHaveBeenCalledWith('Agent', 'graph', 'start')
  const stop = walk(controls).find(node => node.type === 'button')!
  bubble(stop, 'onPointerdown'); bubble(stop, 'onClick')
  expect(processApi.controlHarnessProcess).toHaveBeenCalledWith('Agent', 'graph', 'stop')
  expect(c.openConversation).toHaveBeenCalledTimes(3)
  expect(c.pointerDown).toHaveBeenCalledTimes(3)
})

test('completion and streamed replies preserve the mounted conversation and draft', async () => {
  const c = mountCard(), originalInput = walk(c.root).find(node => node.type === 'textarea')!
  c.pulse.value = { Agent: 1 }; c.liveReply.value = '执行中第一段回复'
  await nextTick()
  c.pulse.value = { Agent: 2 }; c.liveReply.value += '，继续输出'
  await nextTick()
  expect(c.mounts).toHaveBeenCalledOnce()
  expect(c.unmounts).not.toHaveBeenCalled()
  expect(walk(c.root).find(node => node.type === 'textarea')).toBe(originalInput)
  expect(originalInput.props.value).toBe('未发送的草稿')
  expect(walk(c.root).map(node => node.text).join('')).toContain('执行中第一段回复，继续输出')
  expect(walk(c.root).some(node => node.props.class === 'node-body')).toBe(false)
  expect(walk(c.root).some(node => node.props.class === 'node-add-output')).toBe(false)
})

test('the original title and Trigger, Pause, close actions remain available', () => {
  const c = mountCard(), nodes = walk(c.root), event = { stopPropagation() {} }
  expect(nodes.find(node => node.props.class === 'node-header')?.props['data-node-window-titlebar']).toBe('')
  expect(nodes.find(node => node.props.class === 'node-title')?.text).toBe('GPT1')
  nodes.find(node => node.props.class === 'node-trigger')!.props.onClick(event)
  nodes.find(node => node.props.class === 'node-pause')!.props.onClick(event)
  nodes.find(node => node.props['aria-label'] === 'nodeUi.closeAgent')!.props.onClick(event)
  expect(c.trigger).toHaveBeenCalledExactlyOnceWith('Agent')
  expect(c.pause).toHaveBeenCalledExactlyOnceWith('Agent')
  expect(c.close).toHaveBeenCalledOnce()
  expect(c.remove).not.toHaveBeenCalled()
})

test('cards without the conversation slot retain their existing preview and output button', () => {
  const nodes = walk(mountCard(false).root)
  expect(nodes.map(node => node.text).join('')).toContain('普通画布预览')
  expect(nodes.some(node => node.props.class === 'node-add-output')).toBe(true)
})

test('canvas cards no longer expose one-click deletion; detached windows retain close', () => {
  const nodes = walk(mountCard(false, 'text_node', false).root)
  expect(nodes.find(node => node.props.class === 'node-header')?.props['data-node-window-titlebar']).toBeNull()
  expect(nodes.some(node => node.props['aria-label'] === 'board.deleteNode')).toBe(false)
  expect(nodes.some(node => node.props['aria-label'] === 'nodeUi.closeAgent')).toBe(false)
})

test('minimize emits only the window action and retains the composer', () => {
  const c = mountCard(), input = walk(c.root).find(node => node.type === 'textarea')
  walk(c.root).find(node => node.props['aria-label'] === 'nodeUi.minimizeAgent')!.props.onClick({ stopPropagation() {} })
  expect(c.minimize).toHaveBeenCalledOnce()
  expect(c.close).not.toHaveBeenCalled()
  expect(c.pause).not.toHaveBeenCalled()
  expect(c.unmounts).not.toHaveBeenCalled()
  expect(walk(c.root).find(node => node.type === 'textarea')).toBe(input)
})
