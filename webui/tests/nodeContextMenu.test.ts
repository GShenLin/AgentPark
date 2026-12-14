import { afterEach, expect, test, vi } from 'vitest'
import { createRenderer, h, nextTick, ref } from 'vue'
import NodeContextMenu from '../src/components/agent-board/NodeContextMenu.vue'
import { AgentBoardKey, type AgentBoardContext } from '../src/components/agent-board/context'
import { setLocale } from '../src/i18n'
import { getNodeInstancePath } from '../src/nodePathsApi'
import { copyText } from '../src/clipboard'
import { getNodeInstanceConfig, openNodeInstanceNodeFolder } from '../src/api'

const folderDialogProps: Array<Record<string, unknown>> = []

vi.mock('../src/nodePathsApi', () => ({ getNodeInstancePath: vi.fn() }))
vi.mock('../src/clipboard', () => ({ copyText: vi.fn() }))
vi.mock('../src/components/NodeFolderDialog.vue', () => ({
  __esModule: true,
  default: {
    props: ['graphId', 'nodeId', 'nodeName', 'rootPath'],
    emits: ['close'],
    setup(props: Record<string, unknown>) {
      folderDialogProps.push({ ...props })
      return () => h('div', { 'data-node-folder-dialog': 'true', 'data-root-path': props.rootPath })
    },
  },
}))
vi.mock('../src/api', async importOriginal => ({
  ...await importOriginal<typeof import('../src/api')>(),
  getNodeInstanceConfig: vi.fn(),
  openNodeInstanceNodeFolder: vi.fn(),
}))

type HostNode = { tag: string; text: string; children: HostNode[]; parent?: HostNode; props: Record<string, unknown>; querySelector: () => null }
const node = (tag: string, text = ''): HostNode => ({ tag, text, children: [], props: {}, querySelector: () => null })
const body = node('body')
function remove(el: HostNode) {
  if (el.parent) el.parent.children.splice(el.parent.children.indexOf(el), 1)
  el.parent = undefined
}
const renderer = createRenderer<HostNode, HostNode>({
  createElement: node, createText: text => node('#text', text), createComment: () => node('#comment'),
  patchProp: (el, key, _old, value) => { el.props[key] = value },
  setText: (el, value) => { el.text = value },
  setElementText: (el, value) => { el.text = value; el.children = [] },
  insert(el, parent, anchor) {
    remove(el)
    const index = anchor ? parent.children.indexOf(anchor) : parent.children.length
    parent.children.splice(index, 0, el)
    el.parent = parent
  },
  remove,
  parentNode: el => el.parent ?? null,
  nextSibling: el => el.parent?.children[el.parent.children.indexOf(el) + 1] ?? null,
  querySelector: selector => selector === 'body' ? body : null,
})
const walk = (el: HostNode): HostNode[] => [el, ...el.children.flatMap(walk)]
const text = (el: HostNode): string => el.text + el.children.map(text).join('')
const buttons = () => walk(body).filter(el => el.tag === 'button')
const labels = () => buttons().map(el => text(el).trim())
function click(label: string) {
  const button = buttons().find(el => text(el).trim() === label)
  expect(button).toBeDefined()
  ;(button!.props.onClick as (event: Event) => void)(new Event('click'))
}
let unmount: (() => void) | undefined
afterEach(() => {
  unmount?.()
  unmount = undefined
  folderDialogProps.length = 0
  vi.unstubAllGlobals()
  vi.resetAllMocks()
  setLocale('en-US')
})

async function openMenu(location?: { graphId: string; nodeName: string }) {
  vi.stubGlobal('window', Object.assign(new EventTarget(), { innerWidth: 1024, innerHeight: 768 }))
  vi.stubGlobal('document', Object.assign(new EventTarget(), { documentElement: {} }))
  const menu = ref<InstanceType<typeof NodeContextMenu> | null>(null)
  const board = {
    currentGraphId: ref('graph'), nodes: ref([{ id: 'agent', name: 'Agent One' }]),
    nodeConfigs: ref({}), nodeRuns: ref({}), lastError: ref<string | null>(null),
    openWorkFolder: vi.fn<AgentBoardContext['openWorkFolder']>(),
    deleteNodeCard: vi.fn<AgentBoardContext['deleteNodeCard']>().mockResolvedValue(undefined),
    activateBoard: vi.fn(async (_graphId: string) => true),
    openSettings: vi.fn(),
    startGroupChat: vi.fn(),
  }
  const app = renderer.createApp({
    render: () => h(NodeContextMenu, {
      ref: menu, activateBoard: location ? board.activateBoard : undefined, onOpenSettings: board.openSettings,
      onStartGroupChat: board.startGroupChat,
    }),
  })
  app.provide(AgentBoardKey, board as AgentBoardContext)
  app.mount(node('root'))
  unmount = () => app.unmount()
  menu.value!.openAt({ x: 100, y: 100 }, 'agent', location)
  await nextTick()
  return board
}

test('updates node menu labels when the locale changes with the menu open', async () => {
  await openMenu()
  expect(labels()).toEqual(expect.arrayContaining([
    'Save agent profile', 'Duplicate agent', 'Agent configuration',
    'Open agent folder', 'Copy agent path', 'Open working folder', 'Save chat to knowledge library…',
  ]))

  setLocale('zh-CN')
  await nextTick()
  expect(labels()).toEqual(expect.arrayContaining([
    '保存智能体预设', '复制智能体', '智能体配置',
    '打开智能体目录', '复制智能体路径', '打开工作目录', '沉淀聊天到知识库…',
  ]))
})

test.each([
  ['openNodeFolder', 'Open agent folder', 'Opening agent folder…', '正在打开智能体目录…'],
  ['openWorkFolder', 'Open working folder', 'Opening working folder…', '正在打开工作目录…'],
  ['copyNodePath', 'Copy agent path', 'Copying agent path…', '正在复制智能体路径…'],
] as const)('localizes the pending state for %s', async (action, label, pendingEn, pendingZh) => {
  const board = await openMenu()
  const { promise, resolve } = Promise.withResolvers<any>()
  if (action === 'copyNodePath') {
    vi.mocked(getNodeInstancePath).mockResolvedValue({ node_id: 'agent', graph_id: 'graph', path: 'nodes/agent' })
    vi.mocked(copyText).mockReturnValue(promise)
  } else if (action === 'openNodeFolder') {
    vi.mocked(getNodeInstancePath).mockReturnValue(promise)
  } else {
    board[action].mockReturnValue(promise)
  }

  click(label)
  await nextTick()
  expect(labels()).toContain(pendingEn)
  setLocale('zh-CN')
  await nextTick()
  expect(labels()).toContain(pendingZh)

  resolve(action === 'openNodeFolder' ? { node_id: 'agent', graph_id: 'graph', path: 'E:/memories/graph/agent' } : undefined)
  await promise
  await nextTick()
  expect(labels()).toEqual([])
  if (action === 'openNodeFolder') {
    await vi.waitFor(() => expect(folderDialogProps).toEqual([
      { graphId: 'graph', nodeId: 'agent', nodeName: 'Agent One', rootPath: 'E:/memories/graph/agent' },
    ]))
    expect(openNodeInstanceNodeFolder).not.toHaveBeenCalled()
  }
})

test('opens the in-app folder view from the sidebar without navigating or launching system explorer', async () => {
  vi.mocked(getNodeInstanceConfig).mockResolvedValue({
    node: { node_id: 'agent', type_id: 'agent_node', graph_id: 'other' }, version: 1,
  })
  vi.mocked(getNodeInstancePath).mockResolvedValue({
    node_id: 'agent', graph_id: 'other', path: 'E:/memories/other/agent',
  })
  const board = await openMenu({ graphId: 'other', nodeName: 'Other agent' })
  click('Open agent folder')
  await vi.waitFor(() => expect(folderDialogProps).toEqual([
    { graphId: 'other', nodeId: 'agent', nodeName: 'Other agent', rootPath: 'E:/memories/other/agent' },
  ]))
  expect(getNodeInstancePath).toHaveBeenCalledExactlyOnceWith('agent', 'other')
  expect(openNodeInstanceNodeFolder).not.toHaveBeenCalled()
  expect(board.activateBoard).not.toHaveBeenCalled()
})

test('localizes open-node-folder errors without losing the underlying detail', async () => {
  const board = await openMenu()
  setLocale('zh-CN')
  await nextTick()
  vi.mocked(getNodeInstancePath).mockRejectedValue(new Error('folder missing'))

  click('打开智能体目录')
  await vi.waitFor(() => expect(board.lastError.value).toBe('打开智能体目录失败：folder missing'))
  expect(folderDialogProps).toEqual([])
})

test('localizes the copy-path error without losing the underlying detail', async () => {
  const board = await openMenu()
  setLocale('zh-CN')
  await nextTick()
  vi.mocked(getNodeInstancePath).mockRejectedValue(new Error('access denied'))

  click('复制智能体路径')
  await nextTick()
  expect(board.lastError.value).toBe('复制智能体路径失败：access denied')
})

test('opens the reduced sidebar menu without navigating and copies from the clicked project', async () => {
  vi.mocked(getNodeInstanceConfig).mockResolvedValue({
    node: { node_id: 'agent', type_id: 'agent_node', graph_id: 'other', private: true }, version: 1,
  })
  vi.mocked(getNodeInstancePath).mockResolvedValue({ node_id: 'agent', graph_id: 'other', path: 'nodes/other/agent' })
  const board = await openMenu({ graphId: 'other', nodeName: 'Other agent' })
  await nextTick()
  expect(labels()).toHaveLength(11)
  expect(labels()).toContain('Start group chat')
  expect(labels()).toContain('Duplicate agent')
  expect(labels()).not.toContain('Pop out agent')
  expect(labels()).not.toContain('Open working folder')
  expect(labels()).not.toContain('Save chat to knowledge library…')
  expect(labels().at(-1)).toBe('Delete agent')
  expect(labels()).toContain('Make public')
  expect(board.activateBoard).not.toHaveBeenCalled()
  expect(board.openSettings).not.toHaveBeenCalled()
  click('Copy agent path')
  await nextTick()
  expect(getNodeInstancePath).toHaveBeenCalledExactlyOnceWith('agent', 'other')
  expect(copyText).toHaveBeenCalledExactlyOnceWith('nodes/other/agent')
  expect(board.activateBoard).not.toHaveBeenCalled()
})

test('starts a group chat from the sidebar without navigating to the canvas', async () => {
  const board = await openMenu({ graphId: 'other', nodeName: 'Other agent' })
  click('Start group chat')
  await nextTick()
  expect(board.startGroupChat).toHaveBeenCalledExactlyOnceWith('other', 'agent')
  expect(board.activateBoard).not.toHaveBeenCalled()
  expect(labels()).toEqual([])
})

test('confirms the clicked sidebar node in its project without switching the workspace', async () => {
  vi.mocked(getNodeInstanceConfig).mockResolvedValue({
    node: { node_id: 'agent', type_id: 'agent_node', graph_id: 'other' }, version: 1,
  })
  const board = await openMenu({ graphId: 'other', nodeName: 'Other agent' })
  setLocale('zh-CN')
  await nextTick()
  expect(labels()).toContain('复制智能体')
  expect(labels().at(-1)).toBe('删除智能体')

  click('删除智能体')
  await nextTick()
  expect(text(body)).toContain('确定删除智能体“Other agent”及其连线吗？')
  expect(board.deleteNodeCard).not.toHaveBeenCalled()
  click('取消')
  await nextTick()
  expect(labels().at(-1)).toBe('删除智能体')
  expect(board.deleteNodeCard).not.toHaveBeenCalled()

  click('删除智能体')
  await nextTick()
  click('确认删除')
  await vi.waitFor(() => expect(labels()).toEqual([]))
  expect(board.deleteNodeCard).toHaveBeenCalledExactlyOnceWith('agent', 'other')
  expect(board.activateBoard).not.toHaveBeenCalled()
})

test('opens settings for the clicked project only after the menu command is selected', async () => {
  vi.mocked(getNodeInstanceConfig).mockResolvedValue({
    node: { node_id: 'agent', type_id: 'agent_node', graph_id: 'other' }, version: 1,
  })
  const board = await openMenu({ graphId: 'other', nodeName: 'Other agent' })
  expect(board.openSettings).not.toHaveBeenCalled()
  click('Agent configuration')
  expect(board.openSettings).toHaveBeenCalledExactlyOnceWith('agent', 'other')
})
