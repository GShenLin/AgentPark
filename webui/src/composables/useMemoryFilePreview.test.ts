import { afterEach, expect, it, vi } from 'vitest'
import { effectScope, nextTick, reactive, type EffectScope } from 'vue'
import { openFileContainingFolder, previewFile, type FilePreview } from '../api'
import { useMemoryFilePreview } from './useMemoryFilePreview'

vi.mock('../api', () => ({ previewFile: vi.fn(), openFileContainingFolder: vi.fn(), getActiveApiBase: () => '' }))
vi.mock('vue', async importOriginal => ({ ...await importOriginal<typeof import('vue')>(), provide: vi.fn() }))
const scopes: EffectScope[] = []
afterEach(() => { scopes.splice(0).forEach(scope => scope.stop()); vi.resetAllMocks() })

function textFile(path: string, content: string, canOpenFolder = true): FilePreview {
  return { path, content, kind: 'text', mime: 'text/plain', can_open_containing_folder: canOpenFolder }
}

function preview() {
  const context = reactive({ graphId: 'DemoGame', nodeId: 'Hermes Agent1' })
  const scope = effectScope()
  scopes.push(scope)
  const state = scope.run(() => useMemoryFilePreview(() => context))!
  return { context, state, scope }
}

it('reads the clicked file in its owning conversation and displays the resolved path', async () => {
  vi.mocked(previewFile).mockResolvedValue(textFile('D:/DemoGame/说明.md', '# 说明'))
  const { state } = preview()
  await state.open('说明.md')
  expect(previewFile).toHaveBeenCalledWith('说明.md', { graphId: 'DemoGame', nodeId: 'Hermes Agent1' })
  expect([state.path.value, state.content.value, state.loading.value]).toEqual(['D:/DemoGame/说明.md', '# 说明', false])
})

it('shows read failures inside the preview', async () => {
  vi.mocked(previewFile).mockRejectedValue(new Error('HTTP 404: File not found: D:/DemoGame/missing.md'))
  const { state } = preview()
  await state.open('missing.md')
  expect(state.path.value).toBe('missing.md')
  expect(state.error.value).toContain('D:/DemoGame/missing.md')
  expect(state.loading.value).toBe(false)
})

it('keeps source locations out of the file request and resets them on plain opens and close', async () => {
  vi.mocked(previewFile).mockResolvedValue(textFile('D:/DemoGame/main.cpp', 'source'))
  const { state, context } = preview()
  await state.open('main.cpp', undefined, { line: 2, endLine: 3 })
  expect(previewFile).toHaveBeenLastCalledWith('main.cpp', context)
  expect(state.location.value).toEqual({ line: 2, endLine: 3 })
  await state.open('main.cpp')
  expect(state.location.value).toBeUndefined()
  await state.navigate('main.cpp', { line: 1 })
  expect(state.location.value).toEqual({ line: 1 })
  state.close()
  expect(state.location.value).toBeUndefined()
})

it('keeps the most recently clicked file when earlier reads finish later', async () => {
  let finish!: (value: FilePreview) => void
  vi.mocked(previewFile).mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
  vi.mocked(previewFile).mockResolvedValueOnce(textFile('D:/b.md', 'new'))
  const { state } = preview()
  const first = state.open('a.md')
  await state.open('b.md')
  finish(textFile('D:/a.md', 'old')); await first
  expect([state.path.value, state.content.value]).toEqual(['D:/b.md', 'new'])
})

it.each(['close', 'switch node', 'unmount'])('discards a pending read after %s', async action => {
  let finish!: (value: FilePreview) => void
  vi.mocked(previewFile).mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
  const { state, context, scope } = preview()
  const pending = state.open('a.md')
  if (action === 'close') state.close()
  else if (action === 'unmount') scope.stop()
  else { context.nodeId = 'other'; await nextTick() }
  finish(textFile('D:/a.md', 'old')); await pending
  expect([state.path.value, state.content.value, state.loading.value]).toEqual(['', '', false])
})

it('keeps the explicit group sender context for media URLs, downloads and document navigation', async () => {
  vi.mocked(previewFile).mockResolvedValue({ path: 'D:/group/image.png', kind: 'image', mime: 'image/png', can_open_containing_folder: true })
  const { state } = preview()
  const sender = { graphId: 'group-graph', nodeId: 'sender' }
  await state.open('image.png', sender)
  expect(state.kind.value).toBe('image')
  expect(state.content.value).toBe('')
  const raw = new URL(state.rawHref.value, 'http://127.0.0.1:8788')
  expect(raw.searchParams.get('node_id')).toBe('sender')
  expect(new URL(state.downloadHref.value, raw).searchParams.get('download')).toBe('true')
  await state.navigate('D:/group/next.png')
  expect(previewFile).toHaveBeenLastCalledWith('D:/group/next.png', sender)
  state.close()
  expect(state.rawHref.value).toBe('')
  expect(state.downloadHref.value).toBe('')
})

it('does not use the application working directory when a relative file has no owner', async () => {
  const scope = effectScope(); scopes.push(scope)
  const state = scope.run(() => useMemoryFilePreview(() => null))!
  await state.open('Docs/说明.md')
  expect(previewFile).not.toHaveBeenCalled()
  expect(state.error.value).toContain('相对路径文件所属的智能体')
})

it.each([
  ['Docs/说明.md', 'D:/store/graph/node/说明.md'],
  ['/memories/graph/node/说明.md', '/memories/graph/node/说明.md'],
])('opens the containing folder for %s with its preview context', async (reference, expectedPath) => {
  vi.mocked(previewFile).mockResolvedValue(textFile('D:/store/graph/node/说明.md', 'text'))
  const { state } = preview()
  const sender = { graphId: 'graph', nodeId: 'node' }
  await state.open(reference, sender)
  expect(state.canOpenContainingFolder.value).toBe(true)
  await state.openContainingFolder()
  expect(openFileContainingFolder).toHaveBeenCalledWith(expectedPath, sender)
})

it('does not offer the folder action for unsupported or failed previews', async () => {
  vi.mocked(previewFile).mockResolvedValueOnce(textFile('D:/a.md', 'text', false))
  vi.mocked(previewFile).mockRejectedValueOnce(new Error('file not found'))
  const { state } = preview()
  for (const path of ['a.md', 'missing.md']) {
    await state.open(path)
    expect(state.canOpenContainingFolder.value).toBe(false)
    await state.openContainingFolder()
  }
  expect(openFileContainingFolder).not.toHaveBeenCalled()
})

it('reports failures without interrupting the preview and clears them on retry', async () => {
  vi.mocked(previewFile).mockResolvedValue(textFile('D:/a.md', 'text'))
  vi.mocked(openFileContainingFolder).mockRejectedValueOnce(new Error('folder unavailable'))
  const { state } = preview()
  await state.open('a.md')
  await state.openContainingFolder()
  expect(state.containingFolderError.value).toBe('folder unavailable')
  expect(state.error.value).toBe('')
  expect(state.content.value).toBe('text')
  await state.openContainingFolder()
  expect(state.containingFolderError.value).toBe('')
})

it('blocks duplicate clicks and ignores an old folder error after changing files', async () => {
  let fail!: (error: Error) => void
  vi.mocked(openFileContainingFolder).mockImplementationOnce(() => new Promise((_, reject) => { fail = reject }))
  vi.mocked(previewFile).mockResolvedValueOnce(textFile('D:/a.md', 'old')).mockResolvedValueOnce(textFile('D:/b.md', 'new'))
  const { state } = preview()
  await state.open('a.md')
  const pending = state.openContainingFolder()
  expect(state.openingContainingFolder.value).toBe(true)
  await state.openContainingFolder()
  expect(openFileContainingFolder).toHaveBeenCalledTimes(1)
  await state.open('b.md')
  fail(new Error('old error')); await pending
  expect(state.openingContainingFolder.value).toBe(false)
  expect(state.containingFolderError.value).toBe('')
})
