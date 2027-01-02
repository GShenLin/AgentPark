// @vitest-environment happy-dom
import { EditorView } from '@codemirror/view'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { createApp, defineComponent, h, nextTick, provide, ref } from 'vue'
import DesktopProjectConversation from '../src/components/DesktopProjectConversation.vue'
import { AgentBoardKey } from '../src/components/agent-board/context'
import { WORKSPACE_FILE_TAB_DRAG_TYPE } from '../src/components/workspaceFileViewer'
import { useGlobalState } from '../src/composables/useGlobalState'
import {
  agentTabId,
  fileTabId,
  sessionTabId,
  useWorkspaceContentTabs,
} from '../src/composables/useWorkspaceContentTabs'
import { listFiles, previewFile, saveFile } from '../src/api'
import {
  listNodeSessions,
  readSessionDraft,
  readSessionHistory,
  readSessionLive,
  type NodeSession,
} from '../src/nodeSessionsApi'
import { setLocale } from '../src/i18n'

vi.mock('../src/composables/useAppEventStream', () => ({ subscribeAppEvents: vi.fn(() => vi.fn()) }))
vi.mock('../src/composables/useDesktopConversationLocation', () => ({ useDesktopConversationLocation: vi.fn() }))
vi.mock('../src/voice/VoiceCallButton.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/knowledgeSelection', () => ({ loadKnowledgeOptions: vi.fn() }))
vi.mock('../src/api', async importOriginal => ({
  ...await importOriginal<typeof import('../src/api')>(),
  listFiles: vi.fn(),
  previewFile: vi.fn(),
  saveFile: vi.fn(),
}))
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
  markGroupTasksRead: vi.fn(),
  readSessionDraft: vi.fn(),
  saveSessionDraft: vi.fn(),
  sendSessionDraft: vi.fn(),
}))
vi.mock('../src/components/QueuedMessages.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/MemorySaveDialog.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/MarkdownInteractionDialogs.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/MemoryTurnNavigation.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/MessageSelectionSendHost.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/CliSessionPicker.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/MemoryPanel.vue', () => ({
  default: {
    name: 'MemoryPanel',
    render: () => h('div', { class: 'mock-memory-panel' }, 'Mock Agent Memory'),
  },
}))
vi.mock('../src/components/agent-board/NodeInputDock.vue', () => ({
  default: {
    name: 'NodeInputDock',
    setup(_: unknown, { expose }: { expose: (exposed: Record<string, unknown>) => void }) {
      expose({ focusInput: vi.fn() })
      return () => h('div', { class: 'mock-node-input-dock' })
    },
  },
}))

let cleanup: (() => void) | undefined

afterEach(() => {
  cleanup?.()
  cleanup = undefined
  document.body.innerHTML = ''
  localStorage.clear()
  const state = useGlobalState()
  state.selectedNodeId.value = null
  state.currentSessionId.value = null
  state.currentGraphId.value = null
  state.currentGraphWorkingPath.value = ''
  vi.resetAllMocks()
  setLocale('en-US')
})

function makeSession(id: string, title: string, overrides: Partial<NodeSession> = {}): NodeSession {
  return {
    id,
    title,
    created_at: '2026-01-01T00:00:00Z',
    archived: false,
    title_source: null,
    processing: false,
    unread_completion_id: null,
    read_completion_cursor: null,
    ...overrides,
  }
}

function makeDataTransfer() {
  const store = new Map<string, string>()
  return {
    effectAllowed: 'none',
    dropEffect: 'none',
    files: [] as File[],
    get types() { return Array.from(store.keys()) },
    setData(type: string, value: string) { store.set(type, value) },
    getData(type: string) { return store.get(type) ?? '' },
  } as unknown as DataTransfer
}

describe('useWorkspaceContentTabs', () => {
  test('replaces unpinned preview card, preserves pinned cards, and scopes buckets per project', () => {
    const graphId = ref<string | null>('g1')
    const controller = useWorkspaceContentTabs({ graphId, provideFileViewer: false })

    const s1 = controller.openSessionTab({
      graphId: 'g1',
      nodeId: 'agent_a',
      nodeName: 'Agent A',
      nodeType: 'agent_node',
      session: makeSession('s1', 'First Session'),
    })
    expect(s1?.pinned).toBe(false)
    expect(controller.tabs.value).toHaveLength(1)

    // Opening another session replaces the unpinned preview card.
    const s2 = controller.openSessionTab({
      graphId: 'g1',
      nodeId: 'agent_a',
      nodeName: 'Agent A',
      nodeType: 'agent_node',
      session: makeSession('s2', 'Second Session'),
    })
    expect(controller.tabs.value).toHaveLength(1)
    expect(controller.activeTabId.value).toBe(s2?.id)

    // Pinning s2 preserves it when opening a file card and another agent's page.
    controller.togglePinTab(s2!.id)
    expect(controller.tabs.value[0]?.pinned).toBe(true)

    const readme = controller.openFileTab({ path: 'C:/Repo/README.md', name: 'README.md', context: { graphId: 'g1', nodeId: 'agent_a' } })
    expect(controller.tabs.value).toHaveLength(2)
    expect(controller.activeTabId.value).toBe(readme?.id)

    // Pin README and open a non-session agent page -> 3 cards open side-by-side simultaneously.
    controller.togglePinTab(readme!.id)
    const legacy = controller.openAgentTab({ graphId: 'g1', nodeId: 'legacy_node', nodeName: 'Legacy Node', nodeType: 'legacy_type' })
    expect(controller.tabs.value.map(item => item.id)).toEqual([
      sessionTabId('g1', 'agent_a', 's2'),
      fileTabId('C:/Repo/README.md'),
      agentTabId('g1', 'legacy_node'),
    ])
    expect(controller.activeTabId.value).toBe(legacy?.id)

    // Switching projects isolates state and preserves g1's cards on return.
    graphId.value = 'g2'
    expect(controller.tabs.value).toHaveLength(0)
    controller.openFileTab({ path: 'C:/Other/main.ts', name: 'main.ts', context: { graphId: 'g2' } })
    expect(controller.tabs.value).toHaveLength(1)

    graphId.value = 'g1'
    expect(controller.tabs.value).toHaveLength(3)

    // Closing the active last card falls back to its left neighbor.
    controller.closeTab(legacy!.id)
    expect(controller.activeTabId.value).toBe(readme!.id)
  })

  test('respects dirty file confirmation and synchronizes renamed/deleted sessions and nodes', () => {
    const graphId = ref<string | null>('g1')
    const controller = useWorkspaceContentTabs({ graphId, provideFileViewer: false })

    const fileTab = controller.openFileTab({ path: 'C:/Repo/app.ts', name: 'app.ts', context: { graphId: 'g1' } })!
    controller.setFileTabDirty(fileTab.id, true)

    const blocked = controller.openSessionTab(
      { graphId: 'g1', nodeId: 'n1', nodeName: 'A', session: makeSession('s1', 'Chat') },
      { confirmReplace: tab => tab.kind !== 'file' || !tab.dirty },
    )
    expect(blocked).toBeNull()
    expect(controller.activeTabId.value).toBe(fileTab.id)

    expect(controller.closeTab(fileTab.id, { confirmClose: tab => tab.kind !== 'file' || !tab.dirty })).toBe(false)
    expect(controller.tabs.value).toHaveLength(1)

    controller.togglePinTab(fileTab.id)
    const s1 = controller.openSessionTab({ graphId: 'g1', nodeId: 'n1', nodeName: 'Old Name', session: makeSession('s1', 'Initial') })!
    controller.syncProjectNodes('g1', [{ id: 'n1', name: 'Renamed Agent', typeId: 'agent_node' }])
    expect(controller.tabs.value.find(tab => tab.id === s1.id)).toMatchObject({ nodeName: 'Renamed Agent' })

    controller.syncNodeSessions('g1', 'n1', 'Renamed Agent', [makeSession('s1', 'Auto Title', { processing: true })])
    expect(controller.tabs.value.find(tab => tab.id === s1.id)).toMatchObject({ title: 'Auto Title', processing: true })

    controller.syncNodeSessions('g1', 'n1', 'Renamed Agent', [])
    expect(controller.tabs.value.some(tab => tab.id === s1.id)).toBe(false)
  })
})

describe('Desktop separated sidebar and side-by-side independent cards', () => {
  test('opens sessions, other agents, and files as separate side-by-side cards with pin/close, edit/save, and drag-to-chat', async () => {
    setLocale('zh-CN')
    const state = useGlobalState()
    state.currentGraphId.value = 'default'
    state.currentGraphWorkingPath.value = 'C:/Project/Demo'
    state.selectedNodeId.value = 'agent_a'

    const workDir = 'C:/Project/Demo'
    const readmePath = `${workDir}/README.md`
    const sessionsByNode: Record<string, NodeSession[]> = {
      agent_a: [
        makeSession('a1', '甲会话一'),
        makeSession('a2', '甲会话二'),
      ],
      agent_b: [
        makeSession('b1', '乙会话一'),
      ],
    }

    vi.mocked(listNodeSessions).mockImplementation(async target => ({
      sessions: sessionsByNode[target.nodeId] ?? [],
    }))
    vi.mocked(readSessionHistory).mockResolvedValue([])
    vi.mocked(readSessionLive).mockResolvedValue({ node_state: 'idle', active_turn_id: null })
    vi.mocked(readSessionDraft).mockResolvedValue({
      revision: 'rev-1',
      draft: { text: '', attachments: [], skills: [] },
    })
    vi.mocked(listFiles).mockResolvedValue({
      current_path: workDir,
      files: [{ name: 'README.md', path: readmePath, type: 'file' }],
    })
    vi.mocked(previewFile).mockResolvedValue({
      path: readmePath,
      kind: 'text',
      mime: 'text/plain',
      content: '# Hello Workspace',
      can_open_containing_folder: false,
    })
    vi.mocked(saveFile).mockResolvedValue(undefined)

    const nodes = ref([
      { id: 'agent_a', name: '智能体甲', typeId: 'agent_node', workingPath: workDir },
      { id: 'agent_b', name: '智能体乙', typeId: 'agent_node', workingPath: workDir },
      { id: 'legacy_c', name: '旧版智能体', typeId: 'custom_legacy_node', workingPath: workDir },
    ])
    const boardStub = {
      nodes,
      nodeConfigs: ref({}),
      graphSnapshot: ref({ id: 'default' }),
      conversationSessionRequest: ref(null),
      selectNode: (id: string) => { state.selectedNodeId.value = id },
    }

    const host = document.createElement('div')
    document.body.appendChild(host)
    const Harness = defineComponent({
      setup() {
        provide(AgentBoardKey, boardStub as never)
        const contentTabs = useWorkspaceContentTabs({ graphId: state.currentGraphId })
        function onFocusTab(tabId: string) {
          if (!contentTabs.selectTab(tabId)) return
          const tab = contentTabs.activeTab.value
          if (tab?.kind === 'agent' && tab.nodeId !== state.selectedNodeId.value) {
            boardStub.selectNode(tab.nodeId)
          }
        }
        return () => h(DesktopProjectConversation, {
          graphId: 'default',
          projectName: 'default',
          graphs: [],
          graphProfiles: [],
          canConfigure: true,
          sessionsEnabled: true,
          workingPath: workDir,
          settingsOpen: false,
          contentTabs,
          onFocusTab,
          onCloseTab: (id: string) => contentTabs.closeTab(id),
        })
      },
    })
    const app = createApp(Harness)
    app.mount(host)
    cleanup = () => {
      app.unmount()
      host.remove()
    }

    // No separate tab bar — left sidebar card + 1 independent right session card.
    await vi.waitFor(() => {
      expect(host.querySelector('.workspace-agent-sidebar')).not.toBeNull()
      expect(host.querySelector('[role="tablist"]')).toBeNull()
      const cards = host.querySelectorAll('.workspace-pane-card')
      expect(cards).toHaveLength(1)
      expect(cards[0]?.textContent).toContain('甲会话一')
    })

    // Clicking 甲会话二 replaces the unpinned preview card.
    const findSidebarSession = (title: string) => Array.from(host.querySelectorAll<HTMLButtonElement>('.session-row'))
      .find(btn => btn.textContent?.includes(title))
    findSidebarSession('甲会话二')!.click()
    await vi.waitFor(() => {
      const cards = host.querySelectorAll('.workspace-pane-card')
      expect(cards).toHaveLength(1)
      expect(cards[0]?.textContent).toContain('甲会话二')
    })

    // Pin 甲会话二 via its top-right pin button.
    const firstPinBtn = host.querySelector<HTMLButtonElement>('.workspace-card-pin-btn')!
    firstPinBtn.click()
    await nextTick()
    expect(firstPinBtn.getAttribute('aria-pressed')).toBe('true')

    // Switch to Agent B -> opens 乙会话一 as a 2nd independent card side-by-side!
    boardStub.selectNode('agent_b')
    await vi.waitFor(() => {
      const cards = host.querySelectorAll('.workspace-pane-card')
      expect(cards).toHaveLength(2)
      expect(cards[0]?.textContent).toContain('甲会话二')
      expect(cards[1]?.textContent).toContain('乙会话一')
    })

    // Pin 乙会话一, then switch to Legacy Agent C -> 3 independent cards visible simultaneously!
    const secondPinBtn = host.querySelectorAll<HTMLButtonElement>('.workspace-card-pin-btn')[1]!
    secondPinBtn.click()
    await nextTick()
    boardStub.selectNode('legacy_c')
    await vi.waitFor(() => {
      const cards = host.querySelectorAll('.workspace-pane-card')
      expect(cards).toHaveLength(3)
      expect(host.querySelector('.mock-memory-panel')).not.toBeNull()
    })

    // Switch sidebar to 文件夹 and open README.md -> replaces unpinned Legacy C card with a side-by-side File Card!
    const folderBtn = Array.from(host.querySelectorAll<HTMLButtonElement>('.session-sidebar-views button'))
      .find(btn => btn.textContent?.trim() === '文件夹')!
    folderBtn.click()
    await vi.waitFor(() => {
      expect(host.textContent).toContain('README.md')
    })
    const fileRow = Array.from(host.querySelectorAll<HTMLElement>('.file-row'))
      .find(row => row.textContent?.includes('README.md'))!
    fileRow.click()
    await vi.waitFor(() => {
      expect(host.querySelectorAll('.workspace-pane-card')).toHaveLength(3)
      expect(host.querySelector('.workspace-file-tab-pane')).not.toBeNull()
      expect(host.textContent).toContain('Hello Workspace')
    })

    // Edit & save README.md directly inside the side-by-side File Card without switching to a plain textarea.
    await vi.waitFor(() => {
      expect(host.querySelector('.workspace-file-tab-pane .cm-content')).not.toBeNull()
    })
    const cmContent = host.querySelector<HTMLElement>('.workspace-file-tab-pane .cm-content')!
    const cmView = EditorView.findFromDOM(cmContent)
    expect(cmView).not.toBeNull()
    cmView!.dispatch({
      changes: { from: 0, to: cmView!.state.doc.length, insert: '# Updated Side By Side' },
    })
    await nextTick()
    const saveBtn = Array.from(host.querySelectorAll<HTMLButtonElement>('.workspace-file-tab-pane button'))
      .find(btn => btn.textContent?.trim() === '保存')!
    saveBtn.click()
    await vi.waitFor(() => {
      expect(saveFile).toHaveBeenCalledWith(readmePath, '# Updated Side By Side')
    })

    // Drag the File Card header onto the adjacent visible Session Card to insert @file reference!
    const fileCardHeader = host.querySelector<HTMLElement>('.workspace-file-tab-pane .workspace-card-head')!
    const dt = makeDataTransfer()
    const dragStart = new Event('dragstart', { bubbles: true, cancelable: true }) as DragEvent
    Object.defineProperty(dragStart, 'dataTransfer', { value: dt })
    fileCardHeader.dispatchEvent(dragStart)
    expect(JSON.parse(dt.getData(WORKSPACE_FILE_TAB_DRAG_TYPE))).toEqual({
      name: 'README.md',
      path: readmePath,
    })

    const firstSessionPane = host.querySelector<HTMLElement>('.workspace-session-tab-pane')!
    const dropEvent = new Event('drop', { bubbles: true, cancelable: true }) as DragEvent
    Object.defineProperty(dropEvent, 'dataTransfer', { value: dt })
    firstSessionPane.dispatchEvent(dropEvent)
    await nextTick()

    const composerInput = firstSessionPane.querySelector<HTMLElement>('.mention-text-input')
    expect(composerInput?.textContent).toContain('README.md')
    expect(composerInput?.querySelector('.composer-file-mention')).not.toBeNull()

    // Close all cards via their top-right close buttons -> shows empty card while sidebar stays open.
    while (host.querySelector('.workspace-card-close-btn')) {
      const closeBtn = host.querySelector<HTMLButtonElement>('.workspace-card-close-btn')!
      closeBtn.click()
      await nextTick()
    }
    expect(host.querySelector('.workspace-content-empty')).not.toBeNull()
    expect(host.querySelector('.workspace-agent-sidebar')).not.toBeNull()
  })
})
