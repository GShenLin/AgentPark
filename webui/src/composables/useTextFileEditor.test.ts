// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { effectScope, nextTick, ref, type EffectScope } from 'vue'
import { saveFile } from '../api'
import type { MemoryFilePreviewController } from './useMemoryFilePreview'
import { useTextFileEditor } from './useTextFileEditor'

vi.mock('../api', () => ({
  saveFile: vi.fn(),
}))

const scopes: EffectScope[] = []

function createPreviewMock(initialPath = 'C:/docs/README.md', initialContent = '# Hello') {
  const path = ref(initialPath)
  const content = ref(initialContent)
  const loading = ref(false)
  const error = ref('')
  const kind = ref<'text' | 'image' | 'audio' | 'video' | 'pdf' | 'download'>('text')
  const location = ref<{ line: number; endLine?: number } | undefined>(undefined)
  return {
    path,
    content,
    loading,
    error,
    kind,
    location,
  } as unknown as MemoryFilePreviewController
}

beforeEach(() => {
  window.localStorage.clear()
  vi.useFakeTimers()
})

afterEach(() => {
  scopes.splice(0).forEach(scope => scope.stop())
  vi.clearAllMocks()
  vi.useRealTimers()
})

describe('useTextFileEditor', () => {
  it('enables direct Markdown editing immediately and saves manually on demand', async () => {
    vi.mocked(saveFile).mockResolvedValue(undefined)
    const preview = createPreviewMock('C:/docs/README.md', '# Initial')
    const scope = effectScope()
    scopes.push(scope)
    const editor = scope.run(() => useTextFileEditor(preview))!

    expect(editor.isMarkdown.value).toBe(true)
    expect(editor.markdownEditable.value).toBe(true)
    expect(editor.draft.value).toBe('# Initial')
    expect(editor.dirty.value).toBe(false)
    expect(editor.autoSave.value).toBe(false)

    editor.updateDraft('# Updated')
    expect(editor.dirty.value).toBe(true)
    await vi.advanceTimersByTimeAsync(2000)
    expect(saveFile).not.toHaveBeenCalled()

    const saved = await editor.save()
    expect(saved).toBe(true)
    expect(saveFile).toHaveBeenCalledWith('C:/docs/README.md', '# Updated')
    expect(preview.content.value).toBe('# Updated')
    expect(editor.dirty.value).toBe(false)
    expect(editor.savedNotice.value).toBe(true)
  })

  it('supports optional debounced auto-save when toggled on', async () => {
    vi.mocked(saveFile).mockResolvedValue(undefined)
    const preview = createPreviewMock('C:/docs/notes.md', 'old')
    const scope = effectScope()
    scopes.push(scope)
    const editor = scope.run(() => useTextFileEditor(preview))!

    editor.setAutoSave(true)
    editor.updateDraft('new content')
    expect(saveFile).not.toHaveBeenCalled()

    await vi.advanceTimersByTimeAsync(1000)
    expect(saveFile).toHaveBeenCalledWith('C:/docs/notes.md', 'new content')
    expect(editor.dirty.value).toBe(false)
  })

  it('reverts unsaved draft changes back to loaded content', () => {
    const preview = createPreviewMock('C:/docs/notes.md', 'original')
    const scope = effectScope()
    scopes.push(scope)
    const editor = scope.run(() => useTextFileEditor(preview))!

    editor.updateDraft('changed')
    expect(editor.dirty.value).toBe(true)
    expect(editor.revert(false)).toBe(true)
    expect(editor.draft.value).toBe('original')
    expect(editor.dirty.value).toBe(false)
  })

  it('switches to source mode temporarily when opening a specific source line', async () => {
    const preview = createPreviewMock('C:/docs/notes.md', 'a\nb\nc')
    const scope = effectScope()
    scopes.push(scope)
    const editor = scope.run(() => useTextFileEditor(preview))!

    expect(editor.markdownMode.value).toBe('live')
    preview.location.value = { line: 2 }
    await nextTick()
    expect(editor.markdownMode.value).toBe('source')

    preview.location.value = undefined
    await nextTick()
    expect(editor.markdownMode.value).toBe('live')
  })

  it('keeps non-Markdown text files on explicit edit mode and resyncs on reload', async () => {
    vi.mocked(saveFile).mockResolvedValue(undefined)
    const preview = createPreviewMock('C:/src/main.ts', 'const a = 1')
    const scope = effectScope()
    scopes.push(scope)
    const editor = scope.run(() => useTextFileEditor(preview))!

    expect(editor.isMarkdown.value).toBe(false)
    expect(editor.plainEditable.value).toBe(true)
    expect(editor.plainEditing.value).toBe(false)

    editor.startPlainEditing()
    expect(editor.plainEditing.value).toBe(true)
    editor.updateDraft('const a = 2')
    expect(editor.dirty.value).toBe(true)

    await editor.save()
    expect(editor.plainEditing.value).toBe(false)
    expect(preview.content.value).toBe('const a = 2')

    preview.loading.value = true
    await nextTick()
    preview.content.value = 'const a = 3'
    preview.loading.value = false
    await nextTick()
    expect(editor.draft.value).toBe('const a = 3')
  })
})
