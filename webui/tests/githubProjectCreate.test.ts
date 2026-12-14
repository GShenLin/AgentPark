// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createApp, h, nextTick, ref } from 'vue'
import { cloneGithubRepository } from '../src/api'
import ProjectCreateDialog from '../src/components/ProjectCreateDialog.vue'
import { isValidProjectFolderName, joinTargetPath, parseGithubRepoUrl } from '../src/githubRepoUrl'
import { setLocale } from '../src/i18n'

vi.mock('../src/api', async importOriginal => ({
  ...await importOriginal<typeof import('../src/api')>(),
  cloneGithubRepository: vi.fn(),
}))

vi.mock('../src/components/WebFolderPickerDialog.vue', () => ({
  default: {
    props: ['open', 'initialPath', 'title'],
    emits: ['close', 'select'],
    setup(props: { open: boolean }, { emit }: { emit: (event: string, ...args: unknown[]) => void }) {
      return () => (props.open
        ? h('button', {
            type: 'button',
            'data-testid': 'mock-select-folder',
            onClick: () => emit('select', 'E:\\Projects'),
          }, 'Mock select folder')
        : null)
    },
  },
}))

let cleanup: (() => void) | undefined

afterEach(() => {
  cleanup?.()
  cleanup = undefined
  document.body.innerHTML = ''
  vi.resetAllMocks()
  setLocale('en-US')
})

function mountDialog(options: { busy?: boolean; error?: string | null; projectName?: string } = {}) {
  const busy = ref(options.busy ?? false)
  const error = ref<string | null>(options.error ?? null)
  const onCreate = vi.fn()
  const onCancel = vi.fn()
  const appRoot = document.createElement('div')
  appRoot.id = 'app'
  document.body.appendChild(appRoot)
  const host = document.createElement('div')
  appRoot.appendChild(host)
  const app = createApp({
    render: () => h(ProjectCreateDialog, {
      busy: busy.value,
      error: error.value,
      projectName: options.projectName,
      onCreate,
      onCancel,
    }),
  })
  app.mount(host)
  cleanup = () => {
    app.unmount()
    appRoot.remove()
  }
  return { busy, error, onCreate, onCancel }
}

describe('githubRepoUrl helpers', () => {
  it('parses HTTPS, bare github.com, SCP SSH, and ssh:// GitHub URLs', () => {
    expect(parseGithubRepoUrl('https://github.com/octocat/hello-world')).toEqual({
      owner: 'octocat',
      repo: 'hello-world',
      cloneUrl: 'https://github.com/octocat/hello-world.git',
    })
    expect(parseGithubRepoUrl('https://www.github.com/octocat/hello-world.git')).toEqual({
      owner: 'octocat',
      repo: 'hello-world',
      cloneUrl: 'https://github.com/octocat/hello-world.git',
    })
    expect(parseGithubRepoUrl('github.com/octocat/hello-world/')).toEqual({
      owner: 'octocat',
      repo: 'hello-world',
      cloneUrl: 'https://github.com/octocat/hello-world.git',
    })
    expect(parseGithubRepoUrl('git@github.com:octocat/hello-world.git')).toEqual({
      owner: 'octocat',
      repo: 'hello-world',
      cloneUrl: 'git@github.com:octocat/hello-world.git',
    })
    expect(parseGithubRepoUrl('ssh://git@github.com/octocat/hello-world.git')).toEqual({
      owner: 'octocat',
      repo: 'hello-world',
      cloneUrl: 'ssh://git@github.com/octocat/hello-world.git',
    })
  })

  it('rejects non-GitHub and malformed repository URLs', () => {
    expect(parseGithubRepoUrl('')).toBeNull()
    expect(parseGithubRepoUrl('https://gitlab.com/octocat/hello-world')).toBeNull()
    expect(parseGithubRepoUrl('https://github.com/octocat/hello-world/tree/main')).toBeNull()
    expect(parseGithubRepoUrl('--upload-pack=evil')).toBeNull()
    expect(parseGithubRepoUrl('https://token@github.com/octocat/hello-world')).toBeNull()
  })

  it('validates folder names and joins target paths cleanly', () => {
    expect(isValidProjectFolderName('my-project')).toBe(true)
    expect(isValidProjectFolderName('项目 资料')).toBe(true)
    expect(isValidProjectFolderName('../escape')).toBe(false)
    expect(isValidProjectFolderName('CON')).toBe(false)
    expect(isValidProjectFolderName('trailing.')).toBe(false)

    expect(joinTargetPath('E:\\Projects', 'demo')).toBe('E:\\Projects\\demo')
    expect(joinTargetPath('E:\\', 'demo')).toBe('E:\\demo')
    expect(joinTargetPath('/work/projects', 'demo')).toBe('/work/projects/demo')
  })
})

describe('ProjectCreateDialog GitHub clone flow', () => {
  it('auto-fills folder name and project name from GitHub URL, clones, and reuses cached clone on retry', async () => {
    setLocale('zh-CN')
    vi.mocked(cloneGithubRepository).mockResolvedValue({
      path: 'E:\\Projects\\custom-app',
      name: 'custom-app',
      repository_url: 'https://github.com/octocat/hello-world.git',
    })

    const { error, onCreate } = mountDialog()
    await nextTick()

    const githubTab = Array.from(document.body.querySelectorAll<HTMLButtonElement>('[role="tab"]'))
      .find(tab => tab.textContent?.trim() === '从 GitHub 拉取')
    expect(githubTab).toBeDefined()
    githubTab!.click()
    await nextTick()

    const inputs = Array.from(document.body.querySelectorAll<HTMLInputElement>('input.form-text-input'))
    expect(inputs).toHaveLength(3)
    const [repoInput, folderNameInput, projectNameInput] = inputs

    repoInput!.value = 'https://github.com/octocat/hello-world'
    repoInput!.dispatchEvent(new Event('input'))
    await nextTick()

    expect(folderNameInput!.value).toBe('hello-world')
    expect(projectNameInput!.value).toBe('hello-world')

    folderNameInput!.value = 'custom-app'
    folderNameInput!.dispatchEvent(new Event('input'))
    await nextTick()
    expect(projectNameInput!.value).toBe('custom-app')

    projectNameInput!.value = '我的项目'
    projectNameInput!.dispatchEvent(new Event('input'))
    await nextTick()

    const chooseBtn = Array.from(document.body.querySelectorAll<HTMLButtonElement>('button'))
      .find(button => button.textContent?.trim() === '选择文件夹')
    expect(chooseBtn).toBeDefined()
    chooseBtn!.click()
    await nextTick()

    const selectMock = document.body.querySelector<HTMLButtonElement>('[data-testid="mock-select-folder"]')
    expect(selectMock).not.toBeNull()
    selectMock!.click()
    await nextTick()

    expect(document.body.textContent).toContain('将拉取到：E:\\Projects\\custom-app')

    const form = document.body.querySelector<HTMLFormElement>('form.project-create')!
    form.dispatchEvent(new Event('submit', { cancelable: true }))

    await vi.waitFor(() => {
      expect(cloneGithubRepository).toHaveBeenCalledExactlyOnceWith(
        'https://github.com/octocat/hello-world.git',
        'E:\\Projects',
        'custom-app',
      )
      expect(onCreate).toHaveBeenCalledExactlyOnceWith('我的项目', 'E:\\Projects\\custom-app')
    })

    // Simulate a parent save failure and retry: the dialog should reuse the cloned folder instead of re-cloning.
    error.value = 'save failed'
    await nextTick()
    form.dispatchEvent(new Event('submit', { cancelable: true }))
    await nextTick()

    expect(cloneGithubRepository).toHaveBeenCalledTimes(1)
    expect(onCreate).toHaveBeenCalledTimes(2)
    expect(onCreate).toHaveBeenLastCalledWith('我的项目', 'E:\\Projects\\custom-app')
  })

  it('hides the source switcher when attaching a folder to an existing project', async () => {
    setLocale('zh-CN')
    mountDialog({ projectName: '已有项目' })
    await nextTick()

    expect(document.body.querySelector('[role="tablist"]')).toBeNull()
    expect(document.body.textContent).toContain('已有项目')
  })

  it('displays clone errors without emitting create', async () => {
    setLocale('zh-CN')
    vi.mocked(cloneGithubRepository).mockRejectedValue(new Error('HTTP 409: 同名文件或文件夹已存在'))

    const { onCreate } = mountDialog()
    await nextTick()

    const githubTab = Array.from(document.body.querySelectorAll<HTMLButtonElement>('[role="tab"]'))
      .find(tab => tab.textContent?.trim() === '从 GitHub 拉取')!
    githubTab.click()
    await nextTick()

    const [repoInput] = Array.from(document.body.querySelectorAll<HTMLInputElement>('input.form-text-input'))
    repoInput!.value = 'git@github.com:octocat/hello-world.git'
    repoInput!.dispatchEvent(new Event('input'))
    await nextTick()

    const chooseBtn = Array.from(document.body.querySelectorAll<HTMLButtonElement>('button'))
      .find(button => button.textContent?.trim() === '选择文件夹')!
    chooseBtn.click()
    await nextTick()
    document.body.querySelector<HTMLButtonElement>('[data-testid="mock-select-folder"]')!.click()
    await nextTick()

    const form = document.body.querySelector<HTMLFormElement>('form.project-create')!
    form.dispatchEvent(new Event('submit', { cancelable: true }))

    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('同名文件或文件夹已存在')
    })
    expect(onCreate).not.toHaveBeenCalled()
  })
})
