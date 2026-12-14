import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { effectScope, ref, type EffectScope } from 'vue'
import { previewFile } from '../api'
import { useFileSelection } from './useFileSelection'

vi.mock('../api', () => ({ previewFile: vi.fn() }))
vi.mock('vue', async original => ({ ...await original<typeof import('vue')>(), inject: () => open }))
vi.mock('./useGlobalState', () => ({ useGlobalState: () => state }))
const state = { memoryMode: ref('agent'), memoryTitle: ref(''), memoryMeta: ref(''), memoryText: ref(''),
  memoryMessages: ref<unknown[]>([]), memoryLiveMessage: ref(''), memoryThinkingMessage: ref(''),
  memoryInteractiveSessionId: ref(''), lastError: ref('') }
const open = vi.fn(), scopes: EffectScope[] = []
beforeEach(() => { state.memoryMode.value = 'agent'; state.lastError.value = '' })
afterEach(() => { scopes.splice(0).forEach(scope => scope.stop()); vi.clearAllMocks() })
function selection() {
  const scope = effectScope(); scopes.push(scope)
  const selected = vi.fn()
  return { select: scope.run(() => useFileSelection(selected))!, selected }
}
it('keeps text files editable using the inspected canonical path', async () => {
  vi.mocked(previewFile).mockResolvedValue({ path: 'D:/doc.md', kind: 'text', mime: 'text/markdown', content: '# 文档', can_open_containing_folder: true })
  const { select, selected } = selection()
  await select({ path: 'D:/doc.md', name: 'doc.md' })
  expect([state.memoryMode.value, state.memoryMeta.value, state.memoryText.value]).toEqual(['file', 'D:/doc.md', '# 文档'])
  expect(selected).toHaveBeenCalledOnce()
  expect(open).not.toHaveBeenCalled()
})
it('routes binary tree selections into the same preview service', async () => {
  vi.mocked(previewFile).mockResolvedValue({ path: 'D:/image.png', kind: 'image', mime: 'image/png', can_open_containing_folder: true })
  const { select } = selection()
  await select({ path: 'D:/image.png', name: 'image.png' })
  expect(open).toHaveBeenCalledExactlyOnceWith('D:/image.png', null)
  expect(state.memoryMode.value).toBe('agent')
})
it('shows read errors without replacing the active conversation', async () => {
  vi.mocked(previewFile).mockRejectedValue(new Error('HTTP 404'))
  await selection().select({ path: 'D:/missing.md', name: 'missing.md' })
  expect(state.lastError.value).toContain('HTTP 404')
  expect(state.memoryMode.value).toBe('agent')
})
