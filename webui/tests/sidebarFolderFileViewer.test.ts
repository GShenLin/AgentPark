// @vitest-environment happy-dom
import { EditorView } from '@codemirror/view'
import { afterEach, expect, test, vi } from 'vitest'
import { createApp, defineComponent, h, nextTick, ref } from 'vue'
import NodeSessionsPanel from '../src/components/NodeSessionsPanel.vue'
import WorkspaceFileViewerPane from '../src/components/WorkspaceFileViewerPane.vue'
import {
  useWorkspaceFileViewer,
  WORKSPACE_FILE_TAB_DRAG_TYPE,
} from '../src/components/workspaceFileViewer'
import { useMessageAttachments } from '../src/composables/useMessageAttachments'
import { listFiles, previewFile, saveFile } from '../src/api'
import { createNodeSession, listNodeSessions, readSessionDraft, readSessionHistory, readSessionLive } from '../src/nodeSessionsApi'
import { fileMentionText } from '../src/fileMentions'
import { setLocale } from '../src/i18n'

vi.mock('../src/composables/useAppEventStream', () => ({ subscribeAppEvents: vi.fn(() => vi.fn()) }))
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
  sendNodeSessionMessage: vi.fn(),
}))
vi.mock('../src/components/QueuedMessages.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/MemorySaveDialog.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/MarkdownInteractionDialogs.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/MemoryTurnNavigation.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/MessageSelectionSendHost.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/CliSessionPicker.vue', () => ({ default: { render: () => null } }))

let cleanup: (() => void) | undefined

afterEach(() => {
  cleanup?.()
  cleanup = undefined
  document.body.innerHTML = ''
  localStorage.clear()
  vi.resetAllMocks()
  setLocale('en-US')
})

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

function mountWorkspaceHost(options: { workingPath?: string; readOnly?: boolean } = {}) {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const Harness = defineComponent({
    setup() {
      const viewer = useWorkspaceFileViewer()
      return () => h('div', { class: 'test-workspace' }, [
        h(NodeSessionsPanel, {
          graphId: 'default',
          nodeId: 'agent_1',
          nodeType: 'agent_node',
          workingPath: options.workingPath,
          readOnly: options.readOnly,
        }),
        viewer.tabs.value.length
          ? h(WorkspaceFileViewerPane, {
              tabs: viewer.tabs.value,
              activePath: viewer.activePath.value,
              onSelect: viewer.selectTab,
              onCloseTab: viewer.closeTab,
              onClose: viewer.closeAll,
            })
          : null,
      ])
    },
  })
  const app = createApp(Harness)
  app.mount(host)
  cleanup = () => {
    app.unmount()
    host.remove()
  }
  return host
}

function mockSingleSession() {
  vi.mocked(listNodeSessions).mockResolvedValue({
    sessions: [
      {
        id: 'default',
        title: '新会话',
        created_at: 1,
        updated_at: 1,
        archived: false,
        processing: false,
        unread_completion_id: null,
      },
    ],
  })
  vi.mocked(readSessionHistory).mockResolvedValue([])
  vi.mocked(readSessionLive).mockResolvedValue({ node_state: 'idle', active_turn_id: null })
  vi.mocked(readSessionDraft).mockResolvedValue({
    revision: 'rev-1',
    draft: { text: '', attachments: [], skills: [] },
  })
}

test('switches sidebar between 会话 and 文件夹, opens files in right-side tabs, edits/saves, and drags tab to reference file in chat', async () => {
  setLocale('zh-CN')
  mockSingleSession()
  const workDir = 'C:/Project/Demo'
  const readmePath = `${workDir}/README.md`
  const appPath = `${workDir}/src/App.vue`
  vi.mocked(listFiles).mockResolvedValue({
    current_path: workDir,
    files: [
      { name: 'README.md', path: readmePath, type: 'file' },
      { name: 'App.vue', path: appPath, type: 'file' },
    ],
  })
  vi.mocked(previewFile).mockImplementation(async path => ({
    path,
    kind: 'text',
    mime: 'text/plain',
    content: path === readmePath ? '# Demo Project' : '<template>App</template>',
    can_open_containing_folder: false,
  }))
  vi.mocked(saveFile).mockResolvedValue(undefined)

  const host = mountWorkspaceHost({ workingPath: workDir })

  await vi.waitFor(() => {
    expect(host.textContent).toContain('新会话')
  })
  // FileExplorer is lazy-mounted and must not fetch files before switching to 文件夹.
  expect(listFiles).not.toHaveBeenCalled()

  const switcher = host.querySelector('.session-sidebar-views')
  expect(switcher).not.toBeNull()
  const [sessionsBtn, folderBtn] = Array.from(switcher!.querySelectorAll<HTMLButtonElement>('button'))
  expect(sessionsBtn?.textContent?.trim()).toBe('会话')
  expect(folderBtn?.textContent?.trim()).toBe('文件夹')
  expect(sessionsBtn?.getAttribute('aria-pressed')).toBe('true')

  folderBtn!.click()
  await vi.waitFor(() => {
    expect(listFiles).toHaveBeenCalledWith(workDir, '')
    expect(host.textContent).toContain('README.md')
    expect(host.textContent).toContain('App.vue')
  })

  // Click README.md -> opens right-side tabbed file viewer while keeping chat visible.
  const fileRow = (name: string) => Array.from(host.querySelectorAll<HTMLElement>('.file-row'))
    .find(row => row.textContent?.includes(name))
  fileRow('README.md')!.click()

  await vi.waitFor(() => {
    expect(previewFile).toHaveBeenCalledWith(readmePath, { graphId: 'default', nodeId: 'agent_1' })
    expect(host.querySelector('.workspace-file-viewer')).not.toBeNull()
    expect(host.textContent).toContain('Demo Project')
  })

  // Click App.vue -> opens a second tab without duplicating README.md.
  fileRow('App.vue')!.click()
  await vi.waitFor(() => {
    const tabs = host.querySelectorAll('[role="tab"]')
    expect(tabs).toHaveLength(2)
    expect(host.textContent).toContain('<template>App</template>')
  })

  // Clicking an already-open file focuses its existing tab without creating a duplicate.
  fileRow('README.md')!.click()
  await vi.waitFor(() => {
    expect(host.querySelectorAll('[role="tab"]')).toHaveLength(2)
    const activeTab = host.querySelector('[role="tab"][aria-selected="true"]')
    expect(activeTab?.textContent).toContain('README.md')
  })

  // Edit and save README.md directly inside the Markdown Live Preview editor (no Edit button needed).
  await vi.waitFor(() => {
    expect(host.querySelector('.workspace-file-viewer .cm-content')).not.toBeNull()
  })
  const cmContent = host.querySelector<HTMLElement>('.workspace-file-viewer .cm-content')!
  const cmView = EditorView.findFromDOM(cmContent)
  expect(cmView).not.toBeNull()
  cmView!.dispatch({
    changes: { from: 0, to: cmView!.state.doc.length, insert: '# Updated Demo' },
  })
  await nextTick()
  const saveButton = Array.from(host.querySelectorAll<HTMLButtonElement>('.workspace-file-viewer button'))
    .find(button => button.textContent?.trim() === '保存')
  expect(saveButton).toBeDefined()
  saveButton!.click()
  await vi.waitFor(() => {
    expect(saveFile).toHaveBeenCalledWith(readmePath, '# Updated Demo')
  })

  // Drag the active tab onto the agent chat (.session-main) to reference the file in the composer.
  const activeTab = host.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')!
  const dt = makeDataTransfer()
  const dragStart = new Event('dragstart', { bubbles: true, cancelable: true }) as DragEvent
  Object.defineProperty(dragStart, 'dataTransfer', { value: dt })
  activeTab.dispatchEvent(dragStart)

  expect(JSON.parse(dt.getData(WORKSPACE_FILE_TAB_DRAG_TYPE))).toEqual({
    name: 'README.md',
    path: readmePath,
  })
  expect(dt.getData('text/plain')).toBe(fileMentionText(readmePath))

  const sessionMain = host.querySelector<HTMLElement>('.session-main')!
  const dropEvent = new Event('drop', { bubbles: true, cancelable: true }) as DragEvent
  Object.defineProperty(dropEvent, 'dataTransfer', { value: dt })
  sessionMain.dispatchEvent(dropEvent)
  await nextTick()

  const composerInput = host.querySelector<HTMLElement>('.mention-text-input')
  expect(composerInput?.textContent).toContain('README.md')
  expect(composerInput?.querySelector('.composer-file-mention')).not.toBeNull()

  // Closing the active tab falls back to App.vue, and closing the last tab closes the pane.
  const closeReadme = host.querySelector<HTMLButtonElement>('button[aria-label="关闭 README.md"]')!
  closeReadme.click()
  await vi.waitFor(() => {
    expect(host.querySelectorAll('[role="tab"]')).toHaveLength(1)
    expect(host.querySelector('[role="tab"][aria-selected="true"]')?.textContent).toContain('App.vue')
  })

  const closeApp = host.querySelector<HTMLButtonElement>('button[aria-label="关闭 App.vue"]')!
  closeApp.click()
  await nextTick()
  expect(host.querySelector('.workspace-file-viewer')).toBeNull()

  // Clicking + 新建会话 from 文件夹 view switches back to 会话 and creates a new session.
  vi.mocked(createNodeSession).mockResolvedValue({
    id: 's2',
    title: '新会话 2',
    created_at: 2,
    updated_at: 2,
    archived: false,
    processing: false,
    unread_completion_id: null,
  })
  const newSessionBtn = host.querySelector<HTMLButtonElement>('button[aria-label="新建会话"]')!
  newSessionBtn.click()
  await vi.waitFor(() => {
    expect(createNodeSession).toHaveBeenCalledTimes(1)
    expect(sessionsBtn?.getAttribute('aria-pressed')).toBe('true')
  })
})

test('dropping a file-viewer tab onto useMessageAttachments inserts a @file reference instead of an attachment', async () => {
  const text = ref('请看下这个文件')
  const attachments = ref<{ name: string; path: string }[]>([])
  const onError = vi.fn()
  const host = useMessageAttachments({
    text,
    attachments,
    context: () => 'default',
    onError,
  })

  const targetPath = 'C:/Project/Demo/src/main.ts'
  const dt = makeDataTransfer()
  dt.setData(WORKSPACE_FILE_TAB_DRAG_TYPE, JSON.stringify({ name: 'main.ts', path: targetPath }))
  dt.setData('application/x-agentpark-file', JSON.stringify({ name: 'main.ts', path: targetPath, type: 'file' }))

  const dropEvent = {
    preventDefault: vi.fn(),
    stopPropagation: vi.fn(),
    dataTransfer: dt,
    target: null,
  } as unknown as DragEvent

  await host.drop(dropEvent)
  expect(attachments.value).toEqual([])
  expect(text.value).toBe(`请看下这个文件 ${fileMentionText(targetPath)}`)
  expect(onError).not.toHaveBeenCalled()
})

test('hides the folder switcher in read-only mode', async () => {
  setLocale('zh-CN')
  mockSingleSession()
  const host = mountWorkspaceHost({ workingPath: 'C:/Project/Demo', readOnly: true })
  await vi.waitFor(() => {
    expect(host.textContent).toContain('会话')
  })
  expect(host.querySelector('.session-sidebar-views')).toBeNull()
})
