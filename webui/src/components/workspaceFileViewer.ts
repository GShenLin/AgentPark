import { computed, provide, ref, type ComputedRef, type InjectionKey } from 'vue'
import type { FileReadContext } from '../api'
import { fileMentionText } from '../fileMentions'

export const WORKSPACE_FILE_TAB_DRAG_TYPE = 'application/x-agentpark-file-reference'

export type WorkspaceFileTab = {
  path: string
  name: string
  context?: FileReadContext | null
}

export type WorkspaceFileViewerOpenFn = (file: WorkspaceFileTab) => void

export const WorkspaceFileViewerOpenKey: InjectionKey<WorkspaceFileViewerOpenFn> = Symbol('WorkspaceFileViewerOpenKey')
export const WorkspaceFileViewerActivePathKey: InjectionKey<ComputedRef<string>> = Symbol('WorkspaceFileViewerActivePathKey')

export function fileTabDisplayName(path: string, fallbackName = ''): string {
  const cleanName = String(fallbackName || '').trim()
  if (cleanName) return cleanName
  const normalized = String(path || '').trim().replace(/[\\/]+$/, '')
  const index = Math.max(normalized.lastIndexOf('/'), normalized.lastIndexOf('\\'))
  return index >= 0 ? normalized.slice(index + 1) || normalized : normalized
}

function normalizePathKey(path: string): string {
  const trimmed = String(path || '').trim().replace(/[\\/]+/g, '/')
  return /^[A-Za-z]:\//.test(trimmed) ? trimmed.toLowerCase() : trimmed
}

export function sameWorkspaceFilePath(left: string, right: string): boolean {
  return normalizePathKey(left) === normalizePathKey(right)
}

export function writeFileReferenceDragData(
  dataTransfer: DataTransfer | null,
  file: { name: string; path: string },
): void {
  if (!dataTransfer) return
  const path = String(file.path || '').trim()
  if (!path) return
  const name = fileTabDisplayName(path, file.name)
  dataTransfer.setData(WORKSPACE_FILE_TAB_DRAG_TYPE, JSON.stringify({ name, path }))
  dataTransfer.setData('application/x-agentpark-file', JSON.stringify({ name, path, type: 'file' }))
  dataTransfer.setData('text/plain', fileMentionText(path))
  dataTransfer.effectAllowed = 'copy'
}

export function hasFileReferenceDragData(dataTransfer: DataTransfer | null | undefined): boolean {
  if (!dataTransfer?.types) return false
  return Array.from(dataTransfer.types).includes(WORKSPACE_FILE_TAB_DRAG_TYPE)
}

export function readFileReferenceDragData(
  dataTransfer: DataTransfer | null | undefined,
): { name: string; path: string } | null {
  if (!dataTransfer) return null
  const raw = dataTransfer.getData(WORKSPACE_FILE_TAB_DRAG_TYPE)
  if (!raw) return null
  try {
    const parsed = JSON.parse(raw) as Record<string, unknown>
    const path = String(parsed?.path || '').trim()
    if (!path) return null
    return {
      path,
      name: fileTabDisplayName(path, String(parsed?.name || '')),
    }
  } catch {
    return null
  }
}

export function useWorkspaceFileViewer() {
  const tabs = ref<WorkspaceFileTab[]>([])
  const activePath = ref('')

  function openFile(file: WorkspaceFileTab) {
    const path = String(file.path || '').trim()
    if (!path) return
    const existing = tabs.value.find(item => sameWorkspaceFilePath(item.path, path))
    if (existing) {
      if (file.context !== undefined) existing.context = file.context
      activePath.value = existing.path
      return
    }
    const nextTab: WorkspaceFileTab = {
      path,
      name: fileTabDisplayName(path, file.name),
      context: file.context ?? null,
    }
    tabs.value = [...tabs.value, nextTab]
    activePath.value = nextTab.path
  }

  function selectTab(path: string) {
    const target = tabs.value.find(item => sameWorkspaceFilePath(item.path, path))
    if (target) activePath.value = target.path
  }

  function closeTab(path: string) {
    const index = tabs.value.findIndex(item => sameWorkspaceFilePath(item.path, path))
    if (index < 0) return
    const removingActive = sameWorkspaceFilePath(tabs.value[index]!.path, activePath.value)
    const next = tabs.value.filter((_, itemIndex) => itemIndex !== index)
    tabs.value = next
    if (!removingActive) return
    const fallback = next[index] ?? next[index - 1]
    activePath.value = fallback?.path ?? ''
  }

  function closeAll() {
    tabs.value = []
    activePath.value = ''
  }

  const activePathView = computed(() => activePath.value)
  provide(WorkspaceFileViewerOpenKey, openFile)
  provide(WorkspaceFileViewerActivePathKey, activePathView)

  return {
    tabs,
    activePath: activePathView,
    openFile,
    selectTab,
    closeTab,
    closeAll,
  }
}
