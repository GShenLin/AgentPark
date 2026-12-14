import { computed, onScopeDispose, provide, ref, shallowRef, watch, type InjectionKey } from 'vue'
import { openFileContainingFolder, previewFile, type FileReadContext, type FilePreviewKind } from '../api'
import { fileHref } from '../fileHref'
import type { SourceLocation } from '../components/memoryFileLinks'

export const memoryFilePreviewKey: InjectionKey<(path: string, context?: FileReadContext | null, location?: SourceLocation) => Promise<void>> = Symbol('memoryFilePreview')
export const memoryFileContextKey: InjectionKey<() => FileReadContext | null> = Symbol('memoryFileContext')

/** One preview per conversation, bound to the node that owns its links. */
export function useMemoryFilePreview(context: () => FileReadContext | null) {
  const path = ref('')
  const content = ref('')
  const location = ref<SourceLocation>()
  const error = ref('')
  const loading = ref(false)
  const kind = ref<FilePreviewKind>('text')
  const rawHref = ref('')
  const downloadHref = ref('')
  const folderTarget = shallowRef<{ path: string; context?: FileReadContext }>()
  const openingContainingFolder = ref(false)
  const containingFolderError = ref('')
  let activeContext: FileReadContext | null = null
  let requestId = 0

  function resetFolderAction() {
    folderTarget.value = undefined
    openingContainingFolder.value = false
    containingFolderError.value = ''
  }

  function close() {
    requestId++
    path.value = ''
    content.value = ''
    location.value = undefined
    error.value = ''
    loading.value = false
    rawHref.value = ''
    downloadHref.value = ''
    resetFolderAction()
    activeContext = null
  }

  async function open(value: string, override?: FileReadContext | null, sourceLocation?: SourceLocation) {
    const id = ++requestId
    path.value = value
    content.value = ''
    location.value = sourceLocation
    error.value = ''
    loading.value = true
    rawHref.value = ''
    downloadHref.value = ''
    resetFolderAction()
    try {
      const target = override === undefined ? context() : override
      activeContext = target
      if (!target && !/^(?:[A-Za-z]:[\\/]|\/|\\\\)/.test(value)) throw new Error('无法确定相对路径文件所属的智能体。')
      if (target && (!target.nodeId || !target.graphId)) throw new Error('无法确定文件所属的智能体。')
      const file = await previewFile(value, target || undefined)
      if (id !== requestId) return
      activeContext = target
      path.value = file.path
      kind.value = file.kind
      if (file.kind === 'text' && typeof file.content !== 'string') throw new Error('文件预览接口未返回文本内容。')
      content.value = file.kind === 'text' ? file.content : ''
      rawHref.value = fileHref(file.path, target)
      downloadHref.value = fileHref(file.path, target, true)
      if (file.can_open_containing_folder) {
        // Use the displayed file even if workspace settings change. Virtual memory URLs must keep their visibility checks.
        folderTarget.value = { path: value.startsWith('/memories/') ? value : file.path, context: target ? { ...target } : undefined }
      }
    } catch (cause) {
      if (id === requestId) error.value = String((cause as Error)?.message || cause)
    } finally {
      if (id === requestId) loading.value = false
    }
  }

  async function openContainingFolder() {
    const target = folderTarget.value
    if (!target || openingContainingFolder.value) return
    openingContainingFolder.value = true
    containingFolderError.value = ''
    try {
      await openFileContainingFolder(target.path, target.context)
    } catch (cause) {
      if (target === folderTarget.value) containingFolderError.value = String((cause as Error)?.message || cause)
    } finally {
      if (target === folderTarget.value) openingContainingFolder.value = false
    }
  }

  watch(() => [context()?.graphId, context()?.nodeId], close)
  onScopeDispose(close)
  provide(memoryFilePreviewKey, open)
  provide(memoryFileContextKey, context)
  return { path, content, location, error, loading, kind, rawHref, downloadHref, open, close,
    canOpenContainingFolder: computed(() => !!folderTarget.value), openingContainingFolder, containingFolderError, openContainingFolder,
    navigate: (path: string, location?: SourceLocation) => open(path, activeContext, location),
    getContext: () => activeContext,
    mediaFailed: () => { error.value = '媒体文件读取失败，请重试或下载文件。' } }
}

export type MemoryFilePreviewController = ReturnType<typeof useMemoryFilePreview>
