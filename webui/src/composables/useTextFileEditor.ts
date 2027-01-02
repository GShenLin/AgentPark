import { computed, onScopeDispose, ref, watch, type ComputedRef, type Ref } from 'vue'
import { saveFile } from '../api'
import {
  isMarkdownFilePath,
  readStoredMarkdownAutoSave,
  readStoredMarkdownViewMode,
  writeStoredMarkdownAutoSave,
  writeStoredMarkdownViewMode,
  type MarkdownViewMode,
} from '../components/markdown-editor/types'
import { t } from '../i18n'
import type { MemoryFilePreviewController } from './useMemoryFilePreview'

const AUTO_SAVE_DELAY_MS = 1000
const SAVED_NOTICE_DURATION_MS = 2200

export interface UseTextFileEditorOptions {
  readOnly?: Ref<boolean> | ComputedRef<boolean>
}

export function useTextFileEditor(
  preview: MemoryFilePreviewController,
  options: UseTextFileEditorOptions = {},
) {
  const draft = ref('')
  const plainEditing = ref(false)
  const markdownMode = ref<MarkdownViewMode>(readStoredMarkdownViewMode())
  const autoSave = ref(readStoredMarkdownAutoSave())
  const saving = ref(false)
  const saveError = ref('')
  const savedNotice = ref(false)

  let autoSaveTimer: ReturnType<typeof setTimeout> | null = null
  let savedNoticeTimer: ReturnType<typeof setTimeout> | null = null
  let syncedPath = ''

  const readOnly = computed(() => Boolean(options.readOnly?.value))
  const isMarkdown = computed(() => isMarkdownFilePath(preview.path.value))
  const textReady = computed(
    () => preview.kind.value === 'text' && !preview.loading.value && !preview.error.value && Boolean(preview.path.value),
  )
  const markdownEditable = computed(() => isMarkdown.value && textReady.value && !readOnly.value)
  const plainEditable = computed(() => !isMarkdown.value && textReady.value && !readOnly.value)
  const dirty = computed(() => {
    if (!textReady.value || readOnly.value) return false
    if (isMarkdown.value) return draft.value !== preview.content.value
    return plainEditing.value && draft.value !== preview.content.value
  })

  function clearAutoSaveTimer() {
    if (autoSaveTimer !== null) {
      clearTimeout(autoSaveTimer)
      autoSaveTimer = null
    }
  }

  function clearSavedNotice() {
    if (savedNoticeTimer !== null) {
      clearTimeout(savedNoticeTimer)
      savedNoticeTimer = null
    }
    savedNotice.value = false
  }

  function flashSavedNotice() {
    clearSavedNotice()
    savedNotice.value = true
    savedNoticeTimer = setTimeout(() => {
      savedNoticeTimer = null
      savedNotice.value = false
    }, SAVED_NOTICE_DURATION_MS)
  }

  function scheduleAutoSave() {
    clearAutoSaveTimer()
    if (!autoSave.value || !markdownEditable.value || !dirty.value || saving.value) return
    autoSaveTimer = setTimeout(() => {
      autoSaveTimer = null
      void save()
    }, AUTO_SAVE_DELAY_MS)
  }

  function setMarkdownMode(mode: MarkdownViewMode) {
    markdownMode.value = mode
    writeStoredMarkdownViewMode(mode)
  }

  function setAutoSave(enabled: boolean) {
    autoSave.value = enabled
    writeStoredMarkdownAutoSave(enabled)
    if (enabled && markdownEditable.value && dirty.value && !saving.value) {
      scheduleAutoSave()
    } else if (!enabled) {
      clearAutoSaveTimer()
    }
  }

  function updateDraft(next: string) {
    draft.value = next
    saveError.value = ''
    if (savedNotice.value) clearSavedNotice()
    if (isMarkdown.value && autoSave.value) {
      scheduleAutoSave()
    }
  }

  function startPlainEditing() {
    if (!plainEditable.value) return
    draft.value = preview.content.value
    saveError.value = ''
    plainEditing.value = true
  }

  function finishPlainEditing() {
    clearAutoSaveTimer()
    plainEditing.value = false
    saveError.value = ''
  }

  function revert(confirmIfDirty = true): boolean {
    if (saving.value) return false
    if (confirmIfDirty && dirty.value && !window.confirm(t('memory.file.revertConfirm'))) {
      return false
    }
    clearAutoSaveTimer()
    draft.value = preview.content.value
    saveError.value = ''
    return true
  }

  async function save(): Promise<boolean> {
    clearAutoSaveTimer()
    const targetPath = preview.path.value
    if (saving.value || !dirty.value || !targetPath || readOnly.value) return false
    const contentToSave = draft.value
    saving.value = true
    saveError.value = ''
    try {
      await saveFile(targetPath, contentToSave)
      if (preview.path.value !== targetPath) return true
      preview.content.value = contentToSave
      if (!isMarkdown.value) {
        plainEditing.value = false
      }
      flashSavedNotice()
      return true
    } catch (cause) {
      if (preview.path.value === targetPath) {
        saveError.value = cause instanceof Error ? cause.message : String(cause)
      }
      return false
    } finally {
      saving.value = false
      if (isMarkdown.value && autoSave.value && preview.path.value === targetPath && draft.value !== preview.content.value) {
        scheduleAutoSave()
      }
    }
  }

  function confirmLeave(): boolean {
    return !saving.value && (!dirty.value || window.confirm(t('settings.unsavedConfirm')))
  }

  watch(
    () => [preview.path.value, preview.loading.value, preview.kind.value, preview.error.value] as const,
    ([path, loading, kind, error]) => {
      if (!path) {
        clearAutoSaveTimer()
        clearSavedNotice()
        syncedPath = ''
        draft.value = ''
        plainEditing.value = false
        saveError.value = ''
        return
      }
      if (loading) {
        clearAutoSaveTimer()
        clearSavedNotice()
        syncedPath = ''
        plainEditing.value = false
        saveError.value = ''
        return
      }
      if (path !== syncedPath) {
        clearAutoSaveTimer()
        clearSavedNotice()
        plainEditing.value = false
        saveError.value = ''
      }
      if (!error && kind === 'text') {
        if (path !== syncedPath || !dirty.value) {
          draft.value = preview.content.value
        }
        syncedPath = path
      }
    },
    { immediate: true },
  )

  watch(
    () => [preview.path.value, preview.location.value] as const,
    ([path, loc]) => {
      if (!path) return
      if (loc && isMarkdownFilePath(path)) {
        markdownMode.value = 'source'
      } else if (!loc && isMarkdownFilePath(path)) {
        markdownMode.value = readStoredMarkdownViewMode()
      }
    },
    { immediate: true },
  )

  onScopeDispose(() => {
    clearAutoSaveTimer()
    clearSavedNotice()
  })

  return {
    draft,
    plainEditing,
    markdownMode,
    autoSave,
    saving,
    saveError,
    savedNotice,
    readOnly,
    isMarkdown,
    textReady,
    markdownEditable,
    plainEditable,
    dirty,
    setMarkdownMode,
    setAutoSave,
    updateDraft,
    startPlainEditing,
    finishPlainEditing,
    revert,
    save,
    confirmLeave,
  }
}

export type TextFileEditorController = ReturnType<typeof useTextFileEditor>
