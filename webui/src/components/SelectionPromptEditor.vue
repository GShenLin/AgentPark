<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { t } from '../i18n'
import type { SelectionQuoteKind } from './selectionSend'

const props = withDefaults(defineProps<{
  selectedText: string
  excerptKind?: SelectionQuoteKind
  excerptLabel?: string
  modelValue: string
  defaultPrompt: string
  disabled?: boolean
  ariaLabel?: string
}>(), {
  excerptKind: 'text',
  excerptLabel: '',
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
    :class="{ 'is-disabled': disabled, 'is-code-mode': excerptKind === 'code' }"
    @click="onEditorBoxClick"
  >
    <div
      v-if="excerptKind === 'code'"
      class="selection-excerpt selection-excerpt-code"
      :class="{ 'is-armed': excerptArmed }"
      contenteditable="false"
      @mousedown.prevent
      @click.stop="onExcerptClick"
    >
      <div class="selection-excerpt-code-head">
        <span class="selection-excerpt-code-label" :title="excerptLabel || t('memory.selectionSend.codeExcerpt')">
          {{ excerptLabel || t('memory.selectionSend.codeExcerpt') }}
        </span>
        <button
          v-if="!disabled"
          type="button"
          class="selection-excerpt-remove"
          :aria-label="t('memory.selectionSend.removeExcerpt')"
          :title="t('memory.selectionSend.removeExcerpt')"
          @mousedown.prevent
          @click.stop="removeExcerpt"
        >×</button>
      </div>
      <pre class="selection-excerpt-code-body"><code class="selection-excerpt-text">{{ selectedText }}</code></pre>
    </div>
    <span
      v-else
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

<style scoped src="./selectionPromptEditor.css"></style>
