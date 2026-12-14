<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, useId, watch } from 'vue'
import { t } from '../i18n'
import { localizedSkill } from '../i18n/skillCopy'
import { listNodeSkillChoices, type SkillChoice, type SkillTarget } from '../skillMentions'
import { fileMentionText, listNodeFileChoices, mentionAt, type FileChoice, type FileSearchResult } from '../fileMentions'
import { composerTextInput, type ComposerTextInput } from '../composables/composerTextInput'

const props = defineProps<{ text: string; skills: readonly string[]; target?: SkillTarget | null; disabled?: boolean }>()
const emit = defineEmits<{ 'update:text': [text: string]; 'update:skills': [skills: string[]] }>()
const listId = useId()
const mention = ref<ReturnType<typeof mentionAt>>(null)
const catalog = ref<SkillChoice[] | null>(null)
const error = ref('')
const index = ref(0)
const anchor = ref({ left: 0, bottom: 0, width: 0 })
let input: ComposerTextInput | null = null
let request: AbortController | null = null
let dismissed: string | null = null
const fileResult = ref<FileSearchResult | null>(null)
const fileError = ref('')
const filesLoading = ref(false)
let fileRequest: AbortController | null = null
let fileTimer: ReturnType<typeof setTimeout> | undefined
let fileGeneration = 0

const choices = computed(() => {
  const query = mention.value?.query.toLowerCase() ?? ''
  return (catalog.value ?? [])
    .filter(skill => !props.skills.includes(skill.reference))
    .map(skill => ({ ...skill, display: localizedSkill(skill.source, skill.name, skill.description) }))
    .filter(skill => [skill.name, skill.reference, skill.description, skill.display.title, skill.display.description]
      .some(value => value.toLowerCase().includes(query)))
})
type Choice = { kind: 'skill'; id: string; skill: SkillChoice; title: string; unavailable: boolean }
  | { kind: 'file'; id: string; file: FileChoice; title: string; unavailable: false }
const options = computed<Choice[]>(() => [
  ...choices.value.map(skill => ({ kind: 'skill' as const, id: `skill:${skill.reference}`, skill,
    title: skill.display.title === skill.name ? `@${skill.name}` : skill.display.title, unavailable: !!skill.unavailable })),
  ...(fileResult.value?.files ?? []).map(file => ({ kind: 'file' as const, id: `file:${file.relative_path}`, file, title: file.name, unavailable: false as const })),
])
const selectable = computed(() => options.value.filter(option => !option.unavailable))
const activeChoice = computed(() => selectable.value[index.value])
const targetKey = computed(() => props.target ? JSON.stringify(props.target) : '')

function close() {
  mention.value = null
  catalog.value = null
  error.value = ''
  index.value = 0
  request?.abort()
  request = null
  cancelFiles()
  fileResult.value = null
  fileError.value = ''
}

function cancelFiles() {
  fileGeneration++
  clearTimeout(fileTimer)
  fileRequest?.abort()
  fileRequest = null
  filesLoading.value = false
}

function searchFiles(target: SkillTarget, query: string) {
  cancelFiles()
  fileResult.value = null
  fileError.value = ''
  filesLoading.value = true
  const generation = fileGeneration
  async function run() {
    const controller = new AbortController()
    fileRequest = controller
    try {
      const result = await listNodeFileChoices(target, query, controller.signal)
      if (generation !== fileGeneration) return
      fileResult.value = result
      fileError.value = result.error ?? ''
      if (result.indexing) fileTimer = setTimeout(run, 400)
      else filesLoading.value = false
    } catch (cause) {
      if (generation === fileGeneration && !controller.signal.aborted) {
        fileError.value = cause instanceof Error ? cause.message : String(cause)
        filesLoading.value = false
      }
    } finally {
      if (fileRequest === controller) fileRequest = null
    }
  }
  // Coalesce fast typing and cancel obsolete requests before contacting the server.
  fileTimer = setTimeout(run, 80)
}

watch([targetKey, () => props.disabled], () => { close(); dismissed = null; input = null })
watch(() => props.text, value => { if (input && value !== input.value) close() })
watch(() => selectable.value.length, length => { index.value = Math.min(index.value, Math.max(0, length - 1)) })
watch(activeChoice, async skill => {
  await nextTick()
  if (mention.value && skill) document.getElementById(`${listId}-${skill.id}`)?.scrollIntoView({ block: 'nearest' })
})
onBeforeUnmount(close)

async function load(target: SkillTarget) {
  const controller = new AbortController()
  request = controller
  try {
    const skills = await listNodeSkillChoices(target, controller.signal)
    if (!controller.signal.aborted) catalog.value = skills
  } catch (cause) {
    if (!controller.signal.aborted) error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    if (request === controller) request = null
  }
}

function sync(event: Event) {
  if (!props.target || props.disabled || (event as InputEvent).isComposing) return
  const editor = composerTextInput(event.target)
  if (!editor) return
  input = editor
  const current = mentionAt(input.value, input.selectionStart, input.selectionEnd)
  if (!current) { dismissed = null; close(); return }
  if (dismissed === input.value) return
  dismissed = null
  const rect = input.getBoundingClientRect()
  const width = Math.min(Math.max(rect.width, 220), window.innerWidth - 16)
  const left = Math.max(8, Math.min(rect.left, window.innerWidth - width - 8))
  anchor.value = { left, bottom: window.innerHeight - rect.top + 4, width }
  if (mention.value?.query !== current.query) index.value = 0
  if (!mention.value) void load(props.target)
  if (mention.value?.query !== current.query) searchFiles(props.target, current.query)
  mention.value = current
}

function select(option: Choice) {
  if (!input || !mention.value || option.unavailable) return
  const textarea = input
  const { start, end } = mention.value
  const insertion = option.kind === 'file' ? fileMentionText(option.file.path) : ''
  const text = textarea.value.slice(0, start) + insertion + textarea.value.slice(end)
  close()
  dismissed = text
  textarea.replaceRange(insertion, start, end)
  emit('update:text', text)
  if (option.kind === 'skill') emit('update:skills', [...props.skills, option.skill.reference])
  void nextTick(() => {
    textarea.focus()
    textarea.setSelectionRange(start + insertion.length, start + insertion.length)
  })
}

function onKeydown(event: KeyboardEvent) {
  if (!mention.value || composerTextInput(event.target) !== input || event.isComposing || event.keyCode === 229) return
  const { key } = event
  if (key === 'Escape') {
    dismissed = input?.value ?? null
    close()
  } else if ((key === 'ArrowDown' || key === 'ArrowUp') && selectable.value.length) {
    const delta = key === 'ArrowDown' ? 1 : -1
    index.value = (index.value + delta + selectable.value.length) % selectable.value.length
  } else if (key === 'Enter' && !event.shiftKey) {
    // Cancel before executing a native contenteditable edit (which dispatches input synchronously).
    // An open picker owns Enter even when no selectable result is ready.
    event.preventDefault()
    event.stopPropagation()
    if (activeChoice.value) select(activeChoice.value)
    return
  } else if (key === 'Tab' && !event.shiftKey && activeChoice.value) {
    event.preventDefault()
    event.stopPropagation()
    select(activeChoice.value)
    return
  } else return
  event.preventDefault()
  event.stopPropagation()
}

function onKeyup(event: KeyboardEvent) {
  if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) sync(event)
}
</script>

<template>
  <div class="skill-input" @input="sync" @click="sync" @keyup="onKeyup" @keydown.capture="onKeydown"
    @compositionend="sync" @focusout="composerTextInput($event.target) === input && close()">
    <div v-if="skills.length" class="skill-chips">
      <button v-for="skill in skills" :key="skill" type="button" :disabled="disabled"
        :aria-label="t('skillMention.remove', { name: skill })"
        @click="emit('update:skills', skills.filter(name => name !== skill))">@{{ skill }} <span aria-hidden="true">×</span></button>
    </div>
    <slot :aria-controls="mention ? listId : undefined"
      :aria-activedescendant="mention && activeChoice ? `${listId}-${activeChoice.id}` : undefined" />
  </div>
  <Teleport v-if="mention" to="body">
    <div class="skill-choices"
      :style="{ left: `${anchor.left}px`, bottom: `${anchor.bottom}px`, width: `${anchor.width}px` }"
      @mousedown.prevent>
      <strong>{{ t('fileMention.title') }}</strong>
      <p v-if="error" role="alert">{{ error }}</p>
      <p v-if="fileError" role="alert">{{ fileError }}</p>
      <p v-if="filesLoading || (!catalog && !error)" role="status">{{ t(filesLoading ? 'fileMention.indexing' : 'common.loading') }}</p>
      <p v-else-if="!options.length" role="status">{{ t('fileMention.empty') }}</p>
      <p v-if="fileResult?.truncated" role="status">{{ t('fileMention.truncated', { count: fileResult.indexed_count }) }}</p>
      <div :id="listId" role="listbox" :aria-label="t('fileMention.title')">
        <button v-for="option in options" :id="`${listId}-${option.id}`" :key="option.id" type="button"
          role="option" tabindex="-1" :disabled="option.unavailable" :aria-selected="option === activeChoice"
          @pointermove="!option.unavailable && (index = selectable.indexOf(option))" @click="select(option)">
          <b>{{ option.title }} <small>{{ t(option.kind === 'file' ? 'fileMention.file' : 'fileMention.skill') }}</small></b>
          <template v-if="option.kind === 'skill'">
            <small>@{{ option.skill.reference }}</small>
            <small v-if="option.skill.source === 'node_workspace'">{{ t('skillMention.nodeWorkspace') }}</small>
            <small>{{ localizedSkill(option.skill.source, option.skill.name, option.skill.description).description }}</small>
            <small v-if="option.skill.unavailable">{{ t(`skillMention.${option.skill.unavailable}`) }}</small>
          </template>
          <small v-else :title="option.file.path">{{ option.file.relative_path }}</small>
        </button>
      </div>
      <small class="discovery-policy">{{ t('fileMention.policy') }}</small>
    </div>
  </Teleport>
</template>

<style scoped>
.skill-input { min-width: 0; width: 100%; }
.skill-chips { display: flex; flex-wrap: wrap; gap: 4px; margin-bottom: 4px; }
.skill-chips button { max-width: 100%; overflow-wrap: anywhere; border: 1px solid var(--border-subtle); border-radius: 6px; padding: 2px 6px; background: var(--bg-secondary); color: var(--text-accent); font: inherit; cursor: pointer; }
.skill-choices { position: fixed; z-index: 1500; max-height: min(240px, 35dvh); overflow: auto; padding: 6px; border: 1px solid var(--border-subtle); border-radius: 10px; background: var(--bg-primary); color: var(--text-primary); box-shadow: var(--shadow-lg); font-size: 13px; }
.skill-choices > strong, .skill-choices > p { display: block; margin: 0; padding: 5px 7px; overflow-wrap: anywhere; }
.skill-choices button { display: grid; width: 100%; gap: 2px; padding: 6px 7px; border: 0; border-radius: 5px; background: transparent; color: inherit; text-align: left; font: inherit; cursor: pointer; overflow-wrap: anywhere; }
.skill-choices button[aria-selected='true'] { background: var(--bg-secondary); }
.skill-choices button:disabled { opacity: .65; cursor: default; }
.skill-choices b small { display: inline; font-weight: normal; margin-left: 5px; }
.skill-choices .discovery-policy { display: block; padding: 5px 7px; font-size: 11px; }
.skill-choices small { color: var(--text-secondary); display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; }
</style>
