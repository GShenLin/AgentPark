import { inject, onScopeDispose } from 'vue'
import { previewFile } from '../api'
import { useGlobalState } from './useGlobalState'
import { memoryFilePreviewKey } from './useMemoryFilePreview'

/** The file tree keeps text editing; media uses the workspace preview service. */
export function useFileSelection(onTextSelected: () => void) {
  const state = useGlobalState()
  const openPreview = inject(memoryFilePreviewKey, null)
  let requestId = 0
  onScopeDispose(() => { requestId++ })
  return async (file: { name: string; path: string }) => {
    const id = ++requestId
    try {
      const result = await previewFile(file.path)
      if (id !== requestId) return
      if (result.kind !== 'text') {
        if (!openPreview) throw new Error('文件预览服务不可用。')
        await openPreview(result.path, null)
        return
      }
      if (typeof result.content !== 'string') throw new Error('文件预览接口未返回文本内容。')
      state.memoryMode.value = 'file'
      state.memoryTitle.value = file.name
      state.memoryMeta.value = result.path
      state.memoryText.value = result.content
      state.memoryMessages.value = []
      state.memoryLiveMessage.value = ''
      state.memoryThinkingMessage.value = ''
      state.memoryInteractiveSessionId.value = ''
      onTextSelected()
    } catch (error) {
      if (id === requestId) state.lastError.value = `Error reading file: ${String((error as Error)?.message || error)}`
    }
  }
}
