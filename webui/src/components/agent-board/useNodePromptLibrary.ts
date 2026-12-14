import { computed, nextTick, ref, type ComponentPublicInstance } from 'vue'
import { getPrompt, listPrompts, savePrompt, type PromptLibraryKind } from '../../api'
import { t } from '../../i18n'
import { composerTextInput } from '../../composables/composerTextInput'
import type ExpandableTextarea from '../ExpandableTextarea.vue'

export function useNodePromptLibrary(
  props: { enablePromptLibrary?: boolean; fields: Record<string, unknown> },
  getFieldLabel: (key: string) => string,
  showError: (message: string) => void,
) {
  const promptEditors = new Map<string, InstanceType<typeof ExpandableTextarea>>()
  function promptEditorRef(key: string) {
    return (editor: Element | ComponentPublicInstance | null) => {
      if (editor) promptEditors.set(key, editor as InstanceType<typeof ExpandableTextarea>)
      else promptEditors.delete(key)
    }
  }
  const promptActionBusy = ref('')
  const promptMessage = ref<{ key: string; filename: string } | null>(null)
  const promptActionMessage = computed(() => promptMessage.value ? t(promptMessage.value.key, { filename: promptMessage.value.filename }) : '')
  function clearPromptMessage() { promptMessage.value = null }
  const promptLibraryMode = ref<'' | 'save' | 'load'>('')
  const promptLibraryField = ref('')
  const promptLibraryFiles = ref<string[]>([])
  const promptSaveFilename = ref('system_prompt.txt')

  function isPromptLibraryField(key: string) {
    const field = String(key || '').trim()
    return props.enablePromptLibrary && (field === 'system_prompt' || field === 'instruction')
  }

  function isPromptLibraryOpen(key: string) {
    return Boolean(isPromptLibraryField(key) && promptLibraryMode.value && promptLibraryField.value === String(key || '').trim())
  }

  function defaultPromptFilename(key: string) {
    return String(key || '').trim() === 'instruction' ? 'instruction.txt' : 'system_prompt.txt'
  }

  function promptLibraryKindForField(key: string): PromptLibraryKind {
    return String(key || '').trim() === 'instruction' ? 'instruction' : 'system_prompt'
  }

  function ensurePromptLibraryField(key: string) {
    const field = String(key || '').trim()
    if (promptLibraryField.value !== field) {
      promptLibraryField.value = field
      promptSaveFilename.value = defaultPromptFilename(field)
    }
  }

  function normalizePromptFilename(value: string) {
    const filename = String(value || '').trim()
    if (!filename) return ''
    return filename.toLowerCase().endsWith('.txt') ? filename : `${filename}.txt`
  }

  async function refreshPromptLibraryFiles(key: string) {
    promptLibraryFiles.value = (await listPrompts(promptLibraryKindForField(key)))
      .map((item) => String(item || '').trim())
      .filter(Boolean)
      .sort((a, b) => a.localeCompare(b))
  }

  function promptLibrarySelectValue() {
    const filename = normalizePromptFilename(promptSaveFilename.value)
    return promptLibraryFiles.value.includes(filename) ? filename : ''
  }

  function selectPromptLibraryFile(value: string) {
    const filename = normalizePromptFilename(value)
    if (filename) promptSaveFilename.value = filename
  }

  function promptActionError(error: unknown) {
    clearPromptMessage()
    showError(String((error as { message?: unknown })?.message || error || '').trim())
  }

  async function saveSystemPrompt(key: string) {
    if (!isPromptLibraryField(key) || promptActionBusy.value) return
    const content = String(props.fields[key] ?? '')
    if (!content.trim()) {
      promptActionError(t('nodeUi.emptyPrompt', { label: getFieldLabel(key) }))
      return
    }
    const filename = normalizePromptFilename(promptSaveFilename.value)
    if (!filename) {
      promptActionError(t('nodeUi.filenameRequired'))
      return
    }
    promptActionBusy.value = 'save'
    showError('')
    try {
      await savePrompt(promptLibraryKindForField(key), filename, content)
      promptSaveFilename.value = filename
      await refreshPromptLibraryFiles(key)
      promptLibraryMode.value = ''
      promptMessage.value = { key: 'nodeUi.savedFile', filename }
    } catch (error) {
      promptActionError(error)
    } finally {
      promptActionBusy.value = ''
    }
  }

  async function loadSystemPrompt(key: string) {
    await loadPromptFile(key, promptSaveFilename.value)
  }

  async function openPromptLibraryForField(mode: 'save' | 'load', key: string) {
    if (promptActionBusy.value) return
    const sameOpen = promptLibraryMode.value === mode && promptLibraryField.value === String(key || '').trim()
    if (sameOpen) {
      promptLibraryMode.value = ''
      return
    }
    ensurePromptLibraryField(key)
    promptLibraryMode.value = mode
    promptActionBusy.value = 'load'
    showError('')
    try {
      await refreshPromptLibraryFiles(key)
      if (mode === 'load' && promptLibraryFiles.value.length) {
        promptSaveFilename.value = promptLibraryFiles.value[0] || ''
      }
    } catch (error) {
      promptActionError(error)
    } finally {
      promptActionBusy.value = ''
    }
  }

  async function loadPromptFile(key: string, requested: string) {
    if (!isPromptLibraryField(key) || promptActionBusy.value) return
    const filename = normalizePromptFilename(requested)
    if (!filename) {
      promptActionError(t('nodeUi.filenameRequired'))
      return
    }
    promptActionBusy.value = 'load'
    showError('')
    try {
      const content = await getPrompt(promptLibraryKindForField(key), filename)
      promptSaveFilename.value = filename
      const input = composerTextInput(promptEditors.get(key)?.getTextarea() ?? null)
      if (!input) throw new Error(`Prompt editor is unavailable: ${key}`)
      // Keep all existing text, including a selection, when composing prompt fragments.
      const caret = input.selectionEnd
      input.replaceRange(content, caret, caret)
      await nextTick()
      input.focus({ preventScroll: true })
      input.setSelectionRange(caret + content.length, caret + content.length)
      promptLibraryMode.value = ''
      promptMessage.value = { key: 'nodeUi.loadedFile', filename }
    } catch (error) {
      promptActionError(error)
    } finally {
      promptActionBusy.value = ''
    }
  }

  return { promptEditorRef, promptActionBusy, promptActionMessage, promptLibraryMode, promptLibraryField, promptLibraryFiles, promptSaveFilename, isPromptLibraryField, isPromptLibraryOpen, defaultPromptFilename, promptLibrarySelectValue, selectPromptLibraryFile, saveSystemPrompt, loadSystemPrompt, openPromptLibraryForField, clearPromptMessage }
}
