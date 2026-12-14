<script setup lang="ts">
import { inject, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { t } from '../i18n'
import { fileHref } from '../fileHref'
import { memoryFileContextKey } from '../composables/useMemoryFilePreview'
import { useMarkdownInteractions } from '../composables/useMarkdownInteractions'
import { registerComposerTextInput, type ComposerTextInput } from '../composables/composerTextInput'
import { mentionFragment, mentionSelection, readMentionDom, setMentionSelection } from '../composables/fileMentionDom'

defineOptions({ inheritAttrs: false })
const props = defineProps<{ modelValue: string; disabled?: boolean; readonly?: boolean; placeholder?: string; ariaLabel?: string }>()
const emit = defineEmits<{ 'update:modelValue': [value: string]; paste: [event: ClipboardEvent] }>()
const root = ref<HTMLElement | null>(null)
const context = inject(memoryFileContextKey, () => null)
const interaction = useMarkdownInteractions({ context, openLinkedImageAsFile: true })
const href = (path: string) => fileHref(path, context())
const composing = ref(false)
let unregister: (() => void) | undefined
let pendingEdit: { value: string; caret: number } | null = null

function focus(options?: FocusOptions) { root.value?.focus(options) }
defineExpose({ focus, focusInput: focus })

function synchronize() {
  const element = root.value
  if (!element || composing.value) return
  const changed = readMentionDom(element) !== props.modelValue
  const edit = pendingEdit?.value === props.modelValue ? pendingEdit : null
  const focused = document.activeElement === element
  const selected = focused && edit ? { start: edit.caret, end: edit.caret }
    : focused && changed ? mentionSelection(element) : null
  if (changed) element.replaceChildren(mentionFragment(props.modelValue, href))
  if (selected) setMentionSelection(element, selected.start, selected.end)
  pendingEdit = null
}

function replaceRange(text: string, start: number, end: number) {
  const element = root.value
  if (!element || props.disabled || props.readonly) return
  const previous = readMentionDom(element)
  const value = previous.slice(0, start) + text + previous.slice(end)
  const caret = start + text.length
  pendingEdit = { value, caret }
  element.focus()
  setMentionSelection(element, start, end)
  // Native edit commands retain the browser's undo/redo and atomic token deletion.
  const container = document.createElement('div')
  container.append(mentionFragment(text, href))
  const reported = document.execCommand('insertHTML', false, container.innerHTML)
  // WebViews can return false even after performing the edit. Verify the exact
  // serialized result before treating that return value as an insertion failure.
  if (!reported && readMentionDom(element) !== value) {
    pendingEdit = null
    throw new Error('The editor could not insert the file reference.')
  }
  // The editor owns the insertion caret, independently of browser range defaults.
  // Keep it after the token both now and after the controlled model is rendered.
  setMentionSelection(element, caret, caret)
  if (props.modelValue === value) pendingEdit = null
}

function input() {
  if (root.value) emit('update:modelValue', readMentionDom(root.value))
}

function paste(event: ClipboardEvent) {
  emit('paste', event)
  if (event.defaultPrevented || props.disabled || props.readonly) return
  const text = event.clipboardData?.getData('text/plain')
  event.preventDefault()
  if (text && root.value) {
    const selected = mentionSelection(root.value)
    replaceRange(text, selected.start, selected.end)
  }
}

function copy(event: ClipboardEvent, cut = false) {
  if (!root.value || !event.clipboardData) return
  const { start, end } = mentionSelection(root.value)
  if (start === end) return
  event.preventDefault()
  event.clipboardData.setData('text/plain', readMentionDom(root.value).slice(start, end))
  if (cut && !props.disabled && !props.readonly) replaceRange('', start, end)
}

onMounted(() => {
  const element = root.value!
  element.replaceChildren(mentionFragment(props.modelValue, href))
  const adapter: ComposerTextInput = {
    get value() { return readMentionDom(element) },
    get selectionStart() { return mentionSelection(element).start },
    get selectionEnd() { return mentionSelection(element).end },
    focus, setSelectionRange: (start, end) => setMentionSelection(element, start, end),
    getBoundingClientRect: () => element.getBoundingClientRect(), replaceRange,
  }
  unregister = registerComposerTextInput(element, adapter)
})
watch(() => props.modelValue, synchronize, { flush: 'post' })
onBeforeUnmount(() => unregister?.())
</script>

<template>
  <div ref="root" v-bind="$attrs" class="mention-text-input" role="textbox" aria-multiline="true"
    :aria-label="ariaLabel || t('nodeUi.textInput')" :aria-disabled="disabled" :aria-readonly="readonly"
    :contenteditable="!disabled && !readonly" :data-placeholder="placeholder" tabindex="0"
    @input="input" @paste="paste" @copy="copy($event)" @cut="copy($event, true)" @click="interaction.handleClick"
    @compositionstart="composing = true" @compositionend="composing = false; input()" />
</template>

<style scoped>
.mention-text-input { white-space: pre-wrap; overflow-wrap: anywhere; overflow-y: auto; outline: none; cursor: text; }
.mention-text-input:empty::before { content: attr(data-placeholder); color: var(--text-secondary, #87909e); pointer-events: none; }
.mention-text-input[aria-disabled='true'] { opacity: .55; cursor: not-allowed; }
.mention-text-input :deep(.composer-file-mention) { display: inline-flex; align-items: center; gap: .28em; max-width: 100%; vertical-align: baseline; color: var(--file-link-color, #0875d1); text-decoration: none; font-weight: 600; white-space: nowrap; border-radius: 4px; cursor: pointer; user-select: all; }
.mention-text-input :deep(.composer-file-mention:hover) { text-decoration: underline; background: color-mix(in srgb, currentColor 8%, transparent); }
.mention-text-input :deep(.composer-file-mention::before) { content: ''; flex: 0 0 .85em; width: .85em; height: 1em; background: currentColor; clip-path: polygon(0 0, 60% 0, 100% 35%, 100% 100%, 0 100%); }
.mention-text-input :deep(.composer-file-mention span) { max-width: 40ch; overflow: hidden; text-overflow: ellipsis; }
</style>
