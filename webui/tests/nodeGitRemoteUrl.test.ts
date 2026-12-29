// @vitest-environment happy-dom
import { afterEach, expect, test, vi } from 'vitest'
import { createApp, h, nextTick } from 'vue'
import NodeGitDialog from '../src/components/git/NodeGitDialog.vue'
import { getNodeGitStatus, runNodeGitAction, type GitStatusResponse } from '../src/api/git'
import { setLocale } from '../src/i18n'

vi.mock('../src/api/git', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../src/api/git')>()),
  getNodeGitStatus: vi.fn(),
  getNodeGitHistory: vi.fn().mockResolvedValue({ commits: [], has_more: false }),
  runNodeGitAction: vi.fn(),
}))

let cleanup: (() => void) | undefined

afterEach(() => {
  cleanup?.()
  cleanup = undefined
  document.body.innerHTML = ''
  vi.resetAllMocks()
  setLocale('en-US')
})

function makeStatus(overrides: Partial<GitStatusResponse> = {}): GitStatusResponse {
  return {
    is_repo: true,
    workspace_path: 'E:/repo',
    repo_root: 'E:/repo',
    branch: 'main',
    upstream: 'origin/main',
    ahead: 0,
    behind: 0,
    detached: false,
    has_commits: true,
    merging: false,
    rebasing: false,
    remote_name: 'origin',
    remote_url: 'https://github.com/example/old.git',
    remotes: [{ name: 'origin', url: 'https://github.com/example/old.git' }],
    entries: [],
    remote_enabled: false,
    remote_worker_id: '',
    node_working: false,
    ...overrides,
  }
}

function mountDialog() {
  const onClose = vi.fn()
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp({
    render: () => h(NodeGitDialog, { nodeId: 'node-1', graphId: 'work', nodeName: 'Agent 1', onClose }),
  })
  app.mount(host)
  cleanup = () => {
    app.unmount()
    host.remove()
  }
  return { onClose }
}

test('opens remote URL modal with current URL and saves updated remote URL', async () => {
  setLocale('zh-CN')
  const updatedStatus = makeStatus({
    remote_url: 'git@github.com:example/new.git',
    remotes: [{ name: 'origin', url: 'git@github.com:example/new.git' }],
  })
  vi.mocked(getNodeGitStatus).mockResolvedValue(makeStatus())
  vi.mocked(runNodeGitAction).mockResolvedValue({
    ok: true,
    action: 'set_remote_url',
    summary: "Updated remote 'origin' URL.",
    stdout: '',
    stderr: '',
    status: updatedStatus,
  })

  mountDialog()

  await vi.waitFor(() => {
    expect(document.body.textContent).toContain('更换远端地址')
  })

  const openBtn = Array.from(document.body.querySelectorAll<HTMLButtonElement>('button')).find(
    (btn) => btn.textContent?.trim() === '更换远端地址',
  )
  expect(openBtn).toBeDefined()
  openBtn!.click()
  await nextTick()

  const input = document.body.querySelector<HTMLInputElement>('#git-remote-url-input')
  expect(input).not.toBeNull()
  expect(input!.value).toBe('https://github.com/example/old.git')

  input!.value = 'git@github.com:example/new.git'
  input!.dispatchEvent(new Event('input'))
  await nextTick()

  const saveBtn = Array.from(document.body.querySelectorAll<HTMLButtonElement>('button')).find(
    (btn) => btn.textContent?.trim() === '保存',
  )
  expect(saveBtn).toBeDefined()
  saveBtn!.click()

  await vi.waitFor(() => {
    expect(runNodeGitAction).toHaveBeenCalledWith('node-1', 'work', {
      action: 'set_remote_url',
      remote_name: 'origin',
      remote_url: 'git@github.com:example/new.git',
    })
  })
  await nextTick()
  expect(document.body.querySelector('#git-remote-url-input')).toBeNull()
  expect(document.body.textContent).toContain("Updated remote 'origin' URL.")
})

test('supports switching between multiple remotes, displays save errors, and closes overlay on Escape', async () => {
  setLocale('zh-CN')
  vi.mocked(getNodeGitStatus).mockResolvedValue(
    makeStatus({
      remotes: [
        { name: 'origin', url: 'https://github.com/example/origin.git' },
        { name: 'upstream', url: 'https://github.com/example/upstream.git' },
      ],
      remote_name: 'origin',
      remote_url: 'https://github.com/example/origin.git',
    }),
  )
  vi.mocked(runNodeGitAction).mockRejectedValueOnce(new Error('Invalid remote URL'))

  const { onClose } = mountDialog()

  await vi.waitFor(() => {
    expect(document.body.textContent).toContain('更换远端地址')
  })

  const openBtn = Array.from(document.body.querySelectorAll<HTMLButtonElement>('button')).find(
    (btn) => btn.textContent?.trim() === '更换远端地址',
  )
  openBtn!.click()
  await nextTick()

  const select = document.body.querySelector<HTMLSelectElement>('#git-remote-name-select')
  const input = document.body.querySelector<HTMLInputElement>('#git-remote-url-input')
  expect(select).not.toBeNull()
  expect(input!.value).toBe('https://github.com/example/origin.git')

  select!.value = 'upstream'
  select!.dispatchEvent(new Event('change'))
  await nextTick()
  expect(input!.value).toBe('https://github.com/example/upstream.git')

  input!.value = 'https://github.com/example/upstream-v2.git'
  input!.dispatchEvent(new Event('input'))
  await nextTick()

  const form = document.body.querySelector<HTMLFormElement>('form.git-remote-card')
  form!.dispatchEvent(new Event('submit', { cancelable: true }))

  await vi.waitFor(() => {
    expect(runNodeGitAction).toHaveBeenCalledWith('node-1', 'work', {
      action: 'set_remote_url',
      remote_name: 'upstream',
      remote_url: 'https://github.com/example/upstream-v2.git',
    })
    expect(document.body.textContent).toContain('Invalid remote URL')
  })

  window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
  await nextTick()
  expect(document.body.querySelector('#git-remote-url-input')).toBeNull()
  expect(onClose).not.toHaveBeenCalled()
})
