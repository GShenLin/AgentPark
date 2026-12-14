<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { t } from '../i18n'

const props = withDefaults(defineProps<{
  selectedText: string
  modelValue: string
  defaultPrompt: string
  disabled?: boolean
  ariaLabel?: string
}>(), {
  disabled: false,
  ariaLabel: '',
})

const emit = defineEmits<{
  'update:modelValue': [value: string]
  submit: []
  removeExcerpt: []
}>()

const editorBox = ref<HTMLElement | null>(null)
const promptEl = ref<HTMLElement | null>(null)
const isComposing = ref(false)
// The excerpt is an atomic chip: the first Backspace at the prompt start selects
// it, the second removes it. Held-key repeats never delete it.
const excerptArmed = ref(false)

watch(() => props.selectedText, () => { excerptArmed.value = false })

const showDefaultPrompt = computed(() => !props.modelValue && !isComposing.value)

function placeCaretAtEnd(el: HTMLElement) {
  el.focus({ preventScroll: true })
  if (typeof window === 'undefined' || typeof window.getSelection !== 'function') return
  const selection = window.getSelection()
  if (!selection) return
  const range = document.createRange()
  range.selectNodeContents(el)
  range.collapse(false)
  selection.removeAllRanges()
  selection.addRange(range)
}

function focusPrompt(scrollToEnd = false) {
  if (props.disabled || !promptEl.value) return
  placeCaretAtEnd(promptEl.value)
  if (scrollToEnd && editorBox.value) {
    editorBox.value.scrollTop = editorBox.value.scrollHeight
  }
}

function resetPrompt() {
  isComposing.value = false
  if (promptEl.value) promptEl.value.replaceChildren()
  if (props.modelValue) emit('update:modelValue', '')
}

defineExpose({ focusPrompt, resetPrompt })

watch(() => props.modelValue, value => {
  const el = promptEl.value
  if (!el || isComposing.value) return
  const current = (el.textContent || '').replace(/\r\n?/g, '\n')
  if (value === current) return
  if (!value) {
    el.replaceChildren()
  } else {
    el.textContent = value
  }
})

function placeCaretAtStart(el: HTMLElement) {
  el.focus({ preventScroll: true })
  if (typeof window === 'undefined' || typeof window.getSelection !== 'function') return
  const selection = window.getSelection()
  if (!selection) return
  const range = document.createRange()
  range.selectNodeContents(el)
  range.collapse(true)
  selection.removeAllRanges()
  selection.addRange(range)
}

function caretAtPromptStart(): boolean {
  const el = promptEl.value
  if (!el || typeof window === 'undefined' || typeof window.getSelection !== 'function') return false
  const selection = window.getSelection()
  if (!selection || selection.rangeCount === 0 || !selection.isCollapsed) return false
  const range = selection.getRangeAt(0)
  if (range.startContainer !== el && !el.contains(range.startContainer)) return false
  const before = document.createRange()
  before.selectNodeContents(el)
  before.setEnd(range.startContainer, range.startOffset)
  return before.toString().length === 0
}

function removeExcerpt() {
  if (props.disabled) return
  excerptArmed.value = false
  emit('removeExcerpt')
}

function onExcerptClick() {
  if (props.disabled || !promptEl.value) return
  excerptArmed.value = true
  placeCaretAtStart(promptEl.value)
}

function onEditorBoxClick(event: MouseEvent) {
  if (props.disabled || !promptEl.value) return
  const target = event.target as Node | null
  if (target instanceof Element && target.closest('.selection-excerpt')) return
  excerptArmed.value = false
  if (target && (target === promptEl.value || promptEl.value.contains(target))) return
  const selection = typeof window !== 'undefined' && typeof window.getSelection === 'function'
    ? window.getSelection()
    : null
  if (selection && !selection.isCollapsed && editorBox.value && selection.anchorNode && editorBox.value.contains(selection.anchorNode)) {
    return
  }
  placeCaretAtEnd(promptEl.value)
}

function syncPromptFromDom() {
  const el = promptEl.value
  if (!el) return
  const raw = (el.textContent || '').replace(/\r\n?/g, '\n')
  if (!raw || (raw === '\n' && el.querySelectorAll('br').length <= 1)) {
    if (!isComposing.value && el.childNodes.length) el.replaceChildren()
    emit('update:modelValue', '')
    return
  }
  emit('update:modelValue', raw)
}

function onPromptInput() {
  syncPromptFromDom()
}

function onCompositionStart() {
  isComposing.value = true
}

function onCompositionEnd() {
  isComposing.value = false
  syncPromptFromDom()
}

function insertPlainTextAtCursor(text: string) {
  const el = promptEl.value
  if (!el) return
  const normalized = text.replace(/\r\n?/g, '\n')
  const selection = typeof window !== 'undefined' && typeof window.getSelection === 'function'
    ? window.getSelection()
    : null
  if (!selection || selection.rangeCount === 0 || !el.contains(selection.anchorNode)) {
    el.append(document.createTextNode(normalized))
    placeCaretAtEnd(el)
    syncPromptFromDom()
    return
  }
  const range = selection.getRangeAt(0)
  range.deleteContents()
  const textNode = document.createTextNode(normalized)
  range.insertNode(textNode)
  range.setStartAfter(textNode)
  range.collapse(true)
  selection.removeAllRanges()
  selection.addRange(range)
  syncPromptFromDom()
}

function onPromptPaste(event: ClipboardEvent) {
  if (props.disabled) return
  const plain = event.clipboardData?.getData('text/plain') || ''
  if (plain) insertPlainTextAtCursor(plain)
}

function onExcerptDeletionKey(event: KeyboardEvent): boolean {
  if (event.key !== 'Backspace' && event.key !== 'Delete') return false
  if (event.isComposing || isComposing.value || !props.selectedText) return false
  if (excerptArmed.value) {
    event.preventDefault()
    if (!event.repeat) removeExcerpt()
    return true
  }
  if (event.key !== 'Backspace' || !caretAtPromptStart()) return false
  event.preventDefault()
  if (!event.repeat) excerptArmed.value = true
  return true
}

function onPromptKeydown(event: KeyboardEvent) {
  if (onExcerptDeletionKey(event)) return
  if (excerptArmed.value && event.key !== 'Shift') excerptArmed.value = false
  if (event.key !== 'Enter') return
  if (event.isComposing || isComposing.value) return
  if (event.shiftKey) {
    event.preventDefault()
    insertPlainTextAtCursor('\n')
    void nextTick(() => {
      if (editorBox.value) editorBox.value.scrollTop = editorBox.value.scrollHeight
    })
    return
  }
  if (!event.altKey) {
    event.preventDefault()
    emit('submit')
  }
}
</script>

<template>
  <div
    ref="editorBox"
    class="selection-editor-box"
    :class="{ 'is-disabled': disabled }"
    @click="onEditorBoxClick"
  >
    <span
      class="selection-excerpt"
      :class="{ 'is-armed': excerptArmed }"
      contenteditable="false"
      @mousedown.prevent
      @click.stop="onExcerptClick"
    ><span class="selection-excerpt-text">{{ selectedText }}</span><button
      v-if="!disabled"
      type="button"
      class="selection-excerpt-remove"
      :aria-label="t('memory.selectionSend.removeExcerpt')"
      :title="t('memory.selectionSend.removeExcerpt')"
      @mousedown.prevent
      @click.stop="removeExcerpt"
    >×</button></span>
    <span class="selection-prompt-slot">
      <span
        ref="promptEl"
        class="selection-prompt-input"
        :class="{ 'is-empty': showDefaultPrompt }"
        :contenteditable="disabled ? 'false' : 'true'"
        role="textbox"
        aria-multiline="true"
        :tabindex="disabled ? -1 : 0"
        :aria-label="ariaLabel"
        @input="onPromptInput"
        @compositionstart="onCompositionStart"
        @compositionend="onCompositionEnd"
        @keydown="onPromptKeydown"
        @paste.prevent="onPromptPaste"
      />
      <span
        v-if="showDefaultPrompt"
        class="selection-default-prompt"
        aria-hidden="true"
      >{{ defaultPrompt }}</span>
    </span>
  </div>
</template>

<style scoped>
.selection-editor-box {
  min-height: 78px;
  max-height: 200px;
  overflow-y: auto;
  padding: 9px 11px;
  border: 1px solid var(--ui-control-border, var(--border-medium));
  border-radius: 10px;
  background: var(--ui-control-background, var(--bg-primary));
  color: var(--ui-control-text, var(--text-primary));
  font-size: 13.5px;
  line-height: 1.65;
  white-space: pre-wrap;
  word-break: break-word;
  cursor: text;
  transition: border-color var(--transition-fast, 120ms ease), box-shadow var(--transition-fast, 120ms ease);
}

.selection-editor-box:focus-within {
  border-color: #3b82f6;
  box-shadow: 0 0 0 2px rgba(59, 130, 246, 0.2);
}

.selection-editor-box.is-disabled {
  opacity: 0.65;
  cursor: default;
}

.selection-excerpt {
  display: inline;
  padding: 1px 6px;
  margin-right: 6px;
  border-radius: 5px;
  background: var(--selection-excerpt-bg, rgba(59, 130, 246, 0.16));
  color: var(--selection-excerpt-text, #1d4ed8);
  -webkit-box-decoration-break: clone;
  box-decoration-break: clone;
  user-select: none;
  cursor: pointer;
  transition: box-shadow var(--transition-fast, 120ms ease), background-color var(--transition-fast, 120ms ease);
}

.selection-excerpt.is-armed {
  background: var(--selection-excerpt-armed-bg, rgba(239, 68, 68, 0.16));
  color: var(--selection-excerpt-armed-text, var(--accent-red));
  box-shadow: 0 0 0 1.5px var(--accent-red);
}

.selection-excerpt-remove {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 16px;
  height: 16px;
  margin-left: 4px;
  padding: 0;
  border: 0;
  border-radius: 50%;
  background: transparent;
  color: inherit;
  font: inherit;
  font-size: 13px;
  line-height: 1;
  vertical-align: -2px;
  opacity: 0.55;
  cursor: pointer;
}

.selection-excerpt-remove:hover,
.selection-excerpt.is-armed .selection-excerpt-remove {
  opacity: 1;
  background: color-mix(in srgb, currentColor 16%, transparent);
}

.selection-prompt-slot {
  display: inline;
}

.selection-prompt-input {
  display: inline;
  outline: none;
  color: var(--text-primary);
  caret-color: var(--text-primary);
}

.selection-prompt-input.is-empty {
  display: inline-block;
  min-width: 2px;
  height: 1.25em;
  vertical-align: text-bottom;
}

.selection-default-prompt {
  display: inline;
  color: var(--text-tertiary, var(--text-secondary));
  opacity: 0.85;
  pointer-events: none;
  user-select: none;
}
</style>
