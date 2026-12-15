<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, useId, watch } from 'vue'
import { composerTextInput, type ComposerTextInput } from '../composables/composerTextInput'
import {
  filterGroupMentionOptions,
  groupMentionAt,
  type GroupMentionMatch,
  type GroupMentionOption,
} from './groupMentions'

const props = defineProps<{
  text: string
  options?: readonly GroupMentionOption[]
  disabled?: boolean
}>()

const emit = defineEmits<{
  'update:text': [value: string]
}>()

const listId = useId()
const match = ref<GroupMentionMatch | null>(null)
const index = ref(0)
const anchor = ref({ left: 0, bottom: 0, width: 0 })
let input: ComposerTextInput | null = null
let dismissed: string | null = null

const filtered = computed(() =>
  filterGroupMentionOptions(props.options ?? [], match.value?.query ?? ''),
)
const activeChoice = computed(() => filtered.value[index.value])

function close() {
  match.value = null
  index.value = 0
}

watch(() => [props.disabled, props.options?.length], () => {
  close()
  dismissed = null
})

watch(() => props.text, value => {
  if (input && value !== input.value) close()
})

watch(() => filtered.value.length, length => {
  index.value = Math.min(index.value, Math.max(0, length - 1))
})

watch(activeChoice, async choice => {
  await nextTick()
  if (match.value && choice) {
    document.getElementById(`${listId}-${choice.id}`)?.scrollIntoView({ block: 'nearest' })
  }
})

onBeforeUnmount(close)

function sync(event: Event) {
  if (props.disabled || !(props.options?.length) || (event as InputEvent).isComposing) return
  const editor = composerTextInput(event.target)
  if (!editor) return
  input = editor
  const current = groupMentionAt(input.value, input.selectionStart, input.selectionEnd)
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

function select(option: GroupMentionOption) {
  if (!input || !match.value) return
  const editor = input
  const { start, end } = match.value
  const insertion = `@${option.token} `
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
  if (!match.value || !filtered.value.length || composerTextInput(event.target) !== input
      || event.isComposing || event.keyCode === 229) {
    return
  }
  if (event.key === 'Escape') {
    dismissed = input?.value ?? null
    close()
  } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    const delta = event.key === 'ArrowDown' ? 1 : -1
    index.value = (index.value + delta + filtered.value.length) % filtered.value.length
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
    class="group-mention-wrap"
    @input="sync"
    @click="sync"
    @keyup="onKeyup"
    @keydown.capture="onKeydown"
    @compositionend="sync"
    @focusout="composerTextInput($event.target) === input && close()"
  >
    <slot
      :aria-controls="match && filtered.length ? listId : undefined"
      :aria-activedescendant="match && activeChoice ? `${listId}-${activeChoice.id}` : undefined"
    />
  </div>
  <Teleport v-if="match && filtered.length" to="body">
    <div
      class="group-mention-choices"
      :style="{ left: `${anchor.left}px`, bottom: `${anchor.bottom}px`, width: `${anchor.width}px` }"
      @mousedown.prevent
    >
      <strong>@ 指定唤醒智能体</strong>
      <div :id="listId" role="listbox" aria-label="@ 指定唤醒智能体">
        <button
          v-for="(option, idx) in filtered"
          :id="`${listId}-${option.id}`"
          :key="option.id"
          type="button"
          role="option"
          tabindex="-1"
          :aria-selected="option === activeChoice"
          @pointermove="index = idx"
          @click="select(option)"
        >
          <b>
            @{{ option.label }}
            <small v-if="option.isLeader" class="leader-tag">组长</small>
            <small v-else-if="option.kind === 'all'" class="all-tag">全员</small>
            <small v-if="option.nodeId && option.nodeId !== option.label">{{ option.nodeId }}</small>
          </b>
          <small v-if="option.role">{{ option.role }}</small>
        </button>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.group-mention-wrap { min-width: 0; width: 100%; }
.group-mention-choices { position: fixed; z-index: 1500; max-height: min(240px, 35dvh); overflow: auto; padding: 6px; border: 1px solid var(--border-subtle); border-radius: 10px; background: var(--bg-primary); color: var(--text-primary); box-shadow: var(--shadow-lg); font-size: 13px; }
.group-mention-choices > strong { display: block; margin: 0; padding: 5px 7px; font-size: 12px; color: var(--text-secondary); }
.group-mention-choices button { display: grid; width: 100%; gap: 2px; padding: 6px 7px; border: 0; border-radius: 5px; background: transparent; color: inherit; text-align: left; font: inherit; cursor: pointer; overflow-wrap: anywhere; }
.group-mention-choices button[aria-selected='true'] { background: var(--bg-secondary); }
.group-mention-choices b small { display: inline; font-weight: normal; margin-left: 6px; }
.group-mention-choices .leader-tag, .group-mention-choices .all-tag { padding: 1px 5px; border-radius: 4px; background: color-mix(in srgb, var(--text-accent) 14%, transparent); color: var(--text-accent); font-size: 11px; }
.group-mention-choices small { color: var(--text-secondary); display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; }
</style>
