// @vitest-environment happy-dom
import { afterEach, expect, test, vi } from 'vitest'
import { createApp, h, nextTick } from 'vue'
import NodeFolderDialog from '../src/components/NodeFolderDialog.vue'
import { listFiles, previewFile, saveFile } from '../src/api'
import { getNodeInstancePath } from '../src/nodePathsApi'
import { setLocale } from '../src/i18n'

vi.mock('../src/api', async importOriginal => ({
  ...await importOriginal<typeof import('../src/api')>(),
  listFiles: vi.fn(),
  previewFile: vi.fn(),
  saveFile: vi.fn(),
}))

vi.mock('../src/nodePathsApi', () => ({
  getNodeInstancePath: vi.fn(),
}))

let cleanup: (() => void) | undefined

afterEach(() => {
  cleanup?.()
  cleanup = undefined
  document.body.innerHTML = ''
  vi.resetAllMocks()
  setLocale('en-US')
})

function mountDialog(props: { graphId: string; nodeId: string; nodeName: string; rootPath?: string }) {
  const onClose = vi.fn()
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp({ render: () => h(NodeFolderDialog, { ...props, onClose }) })
  app.mount(host)
  cleanup = () => {
    app.unmount()
    host.remove()
  }
  return { onClose }
}

test('lists the agent folder in FileExplorer and previews and saves a selected text file', async () => {
  setLocale('zh-CN')
  const root = 'E:/Project/AgentPark/memories/default/agent_1'
  const configPath = `${root}/config.json`
  vi.mocked(listFiles).mockResolvedValue({
    current_path: root,
    files: [
      { name: 'sessions', path: `${root}/sessions`, type: 'dir' },
      { name: 'config.json', path: configPath, type: 'file' },
    ],
  })
  vi.mocked(previewFile).mockResolvedValue({
    path: configPath,
    kind: 'text',
    mime: 'application/json',
    content: '{"name":"Agent 1"}',
    can_open_containing_folder: false,
  })
  vi.mocked(saveFile).mockResolvedValue(undefined)

  mountDialog({ graphId: 'default', nodeId: 'agent_1', nodeName: 'Agent 1', rootPath: root })

  await vi.waitFor(() => {
    expect(document.body.textContent).toContain('config.json')
    expect(document.body.textContent).toContain('sessions')
  })
  expect(listFiles).toHaveBeenCalledWith(root, '')
  expect(getNodeInstancePath).not.toHaveBeenCalled()

  const rows = Array.from(document.body.querySelectorAll<HTMLElement>('.file-row'))
  const fileRow = rows.find(row => row.textContent?.includes('config.json'))
  expect(fileRow).toBeDefined()
  fileRow!.click()

  await vi.waitFor(() => {
    expect(previewFile).toHaveBeenCalledWith(configPath, undefined)
    expect(document.body.textContent).toContain('{"name":"Agent 1"}')
  })

  const editButton = Array.from(document.body.querySelectorAll<HTMLButtonElement>('button'))
    .find(button => button.textContent?.trim() === '编辑')
  expect(editButton).toBeDefined()
  editButton!.click()
  await nextTick()

  const editor = document.body.querySelector<HTMLTextAreaElement>('textarea.file-preview-plain-editor')
  expect(editor).not.toBeNull()
  editor!.value = '{"name":"Updated"}'
  editor!.dispatchEvent(new Event('input'))
  await nextTick()

  const saveButton = Array.from(document.body.querySelectorAll<HTMLButtonElement>('button'))
    .find(button => button.textContent?.trim() === '保存')
  expect(saveButton).toBeDefined()
  saveButton!.click()

  await vi.waitFor(() => {
    expect(saveFile).toHaveBeenCalledWith(configPath, '{"name":"Updated"}')
  })
})

test('resolves the agent folder path when rootPath is omitted and retries after failure', async () => {
  setLocale('zh-CN')
  const resolved = 'E:/Project/AgentPark/memories/proj/agent_2'
  vi.mocked(getNodeInstancePath)
    .mockRejectedValueOnce(new Error('network down'))
    .mockResolvedValueOnce({ graph_id: 'proj', node_id: 'agent_2', path: resolved })
  vi.mocked(listFiles).mockResolvedValue({
    current_path: resolved,
    files: [{ name: 'notes.md', path: `${resolved}/notes.md`, type: 'file' }],
  })

  mountDialog({ graphId: 'proj', nodeId: 'agent_2', nodeName: 'Agent 2' })

  await vi.waitFor(() => {
    expect(document.body.textContent).toContain('打开智能体目录失败：network down')
  })

  const retryButton = Array.from(document.body.querySelectorAll<HTMLButtonElement>('button'))
    .find(button => button.textContent?.trim() === '重试')
  expect(retryButton).toBeDefined()
  retryButton!.click()

  await vi.waitFor(() => {
    expect(listFiles).toHaveBeenCalledWith(resolved, '')
    expect(document.body.textContent).toContain('notes.md')
  })
})
