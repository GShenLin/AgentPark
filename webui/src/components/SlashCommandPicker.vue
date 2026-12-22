<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, useId, watch } from 'vue'
import type { AcpSlashCommand } from '../acpSessionApi'
import { composerTextInput, type ComposerTextInput } from '../composables/composerTextInput'

const props = defineProps<{
  text: string
  commands?: readonly AcpSlashCommand[]
  disabled?: boolean
}>()

const emit = defineEmits<{
  'update:text': [value: string]
}>()

type SlashMatch = { query: string; start: number; end: number }

const listId = useId()
const wrapRef = ref<HTMLElement | null>(null)
const match = ref<SlashMatch | null>(null)
const index = ref(0)
const anchor = ref({ left: 0, bottom: 0, width: 0 })
let input: ComposerTextInput | null = null
let dismissed: string | null = null

function slashAt(value: string, start: number, end = start): SlashMatch | null {
  if (start !== end) return null
  const before = value.slice(0, start)
  const hit = /^\/([\p{L}\p{N}_:-]*)$/u.exec(before)
  if (!hit) return null
  const suffix = /^[\p{L}\p{N}_:-]*/u.exec(value.slice(start))?.[0] ?? ''
  return { query: hit[1]!, start: 0, end: start + suffix.length }
}

const options = computed(() => {
  const list = props.commands ?? []
  const query = (match.value?.query ?? '').toLowerCase()
  return list.filter(cmd =>
    cmd.name.toLowerCase().includes(query) || cmd.description.toLowerCase().includes(query),
  )
})

const activeChoice = computed(() => options.value[index.value])

function close() {
  match.value = null
  index.value = 0
}

watch(() => [props.disabled, props.commands?.length], () => {
  dismissed = null
  if (props.disabled || !(props.commands?.length)) {
    close()
    return
  }
  const active = typeof document !== 'undefined' ? document.activeElement : null
  if (active && wrapRef.value?.contains(active)) {
    const editor = composerTextInput(active)
    if (editor) {
      syncEditor(editor)
      return
    }
  }
  close()
})

watch(() => props.text, value => {
  if (input && value !== input.value) close()
})

watch(() => options.value.length, length => {
  index.value = Math.min(index.value, Math.max(0, length - 1))
})

watch(activeChoice, async choice => {
  await nextTick()
  if (match.value && choice) {
    document.getElementById(`${listId}-${choice.name}`)?.scrollIntoView({ block: 'nearest' })
  }
})

onBeforeUnmount(close)

function syncEditor(editor: ComposerTextInput) {
  input = editor
  const current = slashAt(input.value, input.selectionStart, input.selectionEnd)
  if (!current) {
    dismissed = null
    close()
    return
  }
  if (dismissed === input.value) return
  dismissed = null
  const rect = input.getBoundingClientRect()
  const width = Math.min(Math.max(rect.width, 220), window.innerWidth - 16)
  const left = Math.max(8, Math.min(rect.left, window.innerWidth - width - 8))
  anchor.value = { left, bottom: window.innerHeight - rect.top + 4, width }
  if (match.value?.query !== current.query) index.value = 0
  match.value = current
}

function sync(event: Event) {
  const editor = composerTextInput(event.target)
  if (editor) input = editor
  if (props.disabled || !(props.commands?.length) || (event as InputEvent).isComposing || !editor) return
  syncEditor(editor)
}

function select(cmd: AcpSlashCommand) {
  if (!input || !match.value) return
  const editor = input
  const { start, end } = match.value
  const insertion = `/${cmd.name} `
  const nextText = editor.value.slice(0, start) + insertion + editor.value.slice(end)
  close()
  dismissed = nextText
  editor.replaceRange(insertion, start, end)
  emit('update:text', nextText)
  void nextTick(() => {
    editor.focus()
    editor.setSelectionRange(start + insertion.length, start + insertion.length)
  })
}

function onKeydown(event: KeyboardEvent) {
  if (!match.value || !options.value.length || composerTextInput(event.target) !== input || event.isComposing || event.keyCode === 229) {
    return
  }
  if (event.key === 'Escape') {
    dismissed = input?.value ?? null
    close()
  } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    const delta = event.key === 'ArrowDown' ? 1 : -1
    index.value = (index.value + delta + options.value.length) % options.value.length
  } else if ((event.key === 'Enter' || event.key === 'Tab') && !event.shiftKey) {
    event.preventDefault()
    event.stopPropagation()
    if (activeChoice.value) select(activeChoice.value)
    return
  } else {
    return
  }
  event.preventDefault()
  event.stopPropagation()
}

function onKeyup(event: KeyboardEvent) {
  if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) sync(event)
}
</script>

<template>
  <div
    ref="wrapRef"
    class="slash-picker-wrap"
    @input="sync"
    @click="sync"
    @keyup="onKeyup"
    @keydown.capture="onKeydown"
    @compositionend="sync"
    @focusout="composerTextInput($event.target) === input && close()"
  >
    <slot
      :aria-controls="match && options.length ? listId : undefined"
      :aria-activedescendant="match && activeChoice ? `${listId}-${activeChoice.name}` : undefined"
    />
  </div>
  <Teleport v-if="match && options.length" to="body">
    <div
      class="slash-choices"
      :style="{ left: `${anchor.left}px`, bottom: `${anchor.bottom}px`, width: `${anchor.width}px` }"
      @mousedown.prevent
    >
      <strong>斜杠命令</strong>
      <div :id="listId" role="listbox" aria-label="斜杠命令">
        <button
          v-for="(cmd, idx) in options"
          :id="`${listId}-${cmd.name}`"
          :key="cmd.name"
          type="button"
          role="option"
          tabindex="-1"
          :aria-selected="cmd === activeChoice"
          @pointermove="index = idx"
          @click="select(cmd)"
        >
          <b>/{{ cmd.name }} <small v-if="cmd.input_hint">{{ cmd.input_hint }}</small></b>
          <small v-if="cmd.description">{{ cmd.description }}</small>
        </button>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.slash-picker-wrap { min-width: 0; width: 100%; }
.slash-choices { position: fixed; z-index: 1500; max-height: min(240px, 35dvh); overflow: auto; padding: 6px; border: 1px solid var(--border-subtle); border-radius: 10px; background: var(--bg-primary); color: var(--text-primary); box-shadow: var(--shadow-lg); font-size: 13px; }
.slash-choices > strong { display: block; margin: 0; padding: 5px 7px; font-size: 12px; color: var(--text-secondary); }
.slash-choices button { display: grid; width: 100%; gap: 2px; padding: 6px 7px; border: 0; border-radius: 5px; background: transparent; color: inherit; text-align: left; font: inherit; cursor: pointer; overflow-wrap: anywhere; }
.slash-choices button[aria-selected='true'] { background: var(--bg-secondary); }
.slash-choices b small { font-weight: normal; color: var(--text-secondary); margin-left: 6px; }
.slash-choices small { color: var(--text-secondary); }
</style>
