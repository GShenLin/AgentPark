<script setup lang="ts">
import { t } from '../i18n'
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useDialogLifecycle } from '../composables/useDialogLifecycle'
import DialogCloseButton from './DialogCloseButton.vue'
import MentionTextInput from './MentionTextInput.vue'

defineOptions({
  inheritAttrs: false,
})

const props = withDefaults(
  defineProps<{
    modelValue: string
    rows?: number
    placeholder?: string
    title?: string
    ariaLabel?: string
    disabled?: boolean
    readonly?: boolean
    inlineOnly?: boolean
    minHeight?: string
    maxHeight?: string
    maxLength?: number
    fileMentions?: boolean
  }>(),
  {
    rows: 3,
    placeholder: '',
    title: '',
    ariaLabel: '',
    disabled: false,
    readonly: false,
    minHeight: '78px',
    maxHeight: 'none',
  },
)

const emit = defineEmits<{
  (event: 'update:modelValue', value: string): void
  (event: 'keydown', value: KeyboardEvent): void
  (event: 'paste', value: ClipboardEvent): void
  (event: 'dragover', value: DragEvent): void
  (event: 'dragleave', value: DragEvent): void
  (event: 'drop', value: DragEvent): void
}>()

const expanded = ref(false)
const dialog = ref<HTMLElement | null>(null)
useDialogLifecycle(dialog, expanded, closeEditor)
const inputTextarea = ref<HTMLTextAreaElement | null>(null)
const expandedTextarea = ref<HTMLTextAreaElement | null>(null)
const mentionInput = ref<InstanceType<typeof MentionTextInput> | null>(null)
const expandedMentionInput = ref<InstanceType<typeof MentionTextInput> | null>(null)

function focusInput() {
  if (props.fileMentions) mentionInput.value?.focus({ preventScroll: true })
  else inputTextarea.value?.focus({ preventScroll: true })
}
function getTextarea() {
  return expanded.value ? expandedTextarea.value : inputTextarea.value
}
defineExpose({ focusInput, getTextarea })

function updateValue(event: Event) {
  const textarea = event.target as HTMLTextAreaElement
  emit('update:modelValue', textarea.value)
}

async function openEditor() {
  const selection = inputTextarea.value
    ? [inputTextarea.value.selectionStart, inputTextarea.value.selectionEnd] as const
    : null
  expanded.value = true
  await nextTick()
  expandedTextarea.value?.focus()
  if (selection) expandedTextarea.value?.setSelectionRange(...selection)
  expandedMentionInput.value?.focus()
}

async function closeEditor() {
  const selection = expandedTextarea.value
    ? [expandedTextarea.value.selectionStart, expandedTextarea.value.selectionEnd] as const
    : null
  expanded.value = false
  await nextTick()
  if (selection) inputTextarea.value?.setSelectionRange(...selection)
}

if (typeof CSS !== 'undefined' && !CSS.supports('field-sizing', 'content')) {
  let observer: ResizeObserver | undefined
  let frame: number | undefined
  let observedWidth = 0

  function scheduleResize() {
    if (frame !== undefined) return
    frame = requestAnimationFrame(() => {
      frame = undefined
      const textarea = inputTextarea.value
      if (!textarea) return
      textarea.style.height = '0px'
      const borderHeight = textarea.offsetHeight - textarea.clientHeight
      textarea.style.height = `${textarea.scrollHeight + borderHeight}px`
    })
  }

  watch(() => props.modelValue, scheduleResize, { flush: 'post' })
  onMounted(() => {
    scheduleResize()
    const textarea = inputTextarea.value
    if (!textarea || typeof ResizeObserver === 'undefined') return
    observer = new ResizeObserver(([entry]) => {
      if (!entry || entry.contentRect.width === observedWidth) return
      observedWidth = entry.contentRect.width
      scheduleResize()
    })
    observer.observe(textarea)
  })
  onBeforeUnmount(() => {
    observer?.disconnect()
    if (frame !== undefined) cancelAnimationFrame(frame)
  })
}
</script>

<template>
  <div
    class="expandable-textarea"
    :class="{ 'inline-only': inlineOnly }"
    :style="{
      '--expandable-textarea-min-height': minHeight,
      '--expandable-textarea-max-height': maxHeight,
    }"
  >
    <MentionTextInput v-if="fileMentions" ref="mentionInput" v-bind="$attrs" class="expandable-textarea__input"
      :model-value="modelValue" :placeholder="placeholder" :aria-label="ariaLabel" :disabled="disabled" :readonly="readonly"
      @update:model-value="emit('update:modelValue', $event)" @keydown="emit('keydown', $event)"
      @paste="emit('paste', $event)" @dragover="emit('dragover', $event)" @dragleave="emit('dragleave', $event)" @drop="emit('drop', $event)" />
    <textarea v-else
      ref="inputTextarea"
      v-bind="$attrs"
      class="expandable-textarea__input"
      :maxlength="maxLength"
      :value="modelValue"
      :rows="rows"
      :placeholder="placeholder"
      :aria-label="ariaLabel || t('nodeUi.textInput')"
      :disabled="disabled"
      :readonly="readonly"
      @input="updateValue"
      @keydown="emit('keydown', $event)"
      @paste="emit('paste', $event)"
      @dragover="emit('dragover', $event)"
      @dragleave="emit('dragleave', $event)"
      @drop="emit('drop', $event)"
    ></textarea>

    <button
      v-if="!inlineOnly"
      class="expandable-textarea__expand"
      type="button"
      :aria-label="t('nodeUi.expandEditor')"
      :title="t('nodeUi.expandEditor')"
      :disabled="disabled"
      @click="openEditor"
    >
      <span class="expandable-textarea__expand-icon" aria-hidden="true"></span>
    </button>
  </div>

  <Teleport to="body">
    <div
      v-if="expanded && !inlineOnly"
      class="expandable-textarea__backdrop"
      role="presentation"
      @click.self="closeEditor"
    >
      <section
        ref="dialog"
        tabindex="-1"
        class="expandable-textarea__dialog"
        role="dialog"
        aria-modal="true"
        :aria-label="title || t('nodeUi.textEditor')"
      >
        <header class="expandable-textarea__header">
          <strong>{{ title || t('nodeUi.textEditor') }}</strong>
          <DialogCloseButton :aria-label="t('nodeUi.closeEditor')" @click="closeEditor" />
        </header>

        <MentionTextInput v-if="fileMentions" ref="expandedMentionInput" class="expandable-textarea__editor"
          :model-value="modelValue" :placeholder="placeholder" :aria-label="ariaLabel" :disabled="disabled" :readonly="readonly"
          @update:model-value="emit('update:modelValue', $event)" @paste="emit('paste', $event)"
          @dragover="emit('dragover', $event)" @dragleave="emit('dragleave', $event)" @drop="emit('drop', $event)" />
        <textarea v-else
          ref="expandedTextarea"
          class="expandable-textarea__editor"
          :maxlength="maxLength"
          :value="modelValue"
          :placeholder="placeholder"
          :aria-label="ariaLabel || t('nodeUi.textInput')"
          :readonly="readonly"
          @input="updateValue"
          @paste="emit('paste', $event)"
          @dragover="emit('dragover', $event)"
          @dragleave="emit('dragleave', $event)"
          @drop="emit('drop', $event)"
        ></textarea>
      </section>
    </div>
  </Teleport>
</template>

<style scoped src="./ExpandableTextarea.css"></style>
