<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  readNodeGitFile,
  writeNodeGitFile,
  type GitDiffResponse,
  type ResolvedVcsProvider,
} from '../../api/git'
import { ApiHttpError } from '../../api/http'
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import { parseFilePatches } from '../../utils/responseMetadataDiff'
import ActionButton from '../ActionButton.vue'
import MessageSelectionSendHost from '../MessageSelectionSendHost.vue'
import ResponseFileDiff from '../ResponseFileDiff.vue'
import { resolveGitDiffContextTarget } from './gitDiffSelection'
import { applyLineEdits, pruneUnchangedLineEdits } from './inlineDiffEdits'
import type { GitFileSelection } from './types'

const props = defineProps<{
  nodeId: string
  graphId: string
  vcs?: ResolvedVcsProvider
  selected: GitFileSelection | null
  diff: GitDiffResponse | null
  loadingDiff: boolean
  diffError: string
  nodeWorking: boolean
  hasParallelUnstaged?: boolean
}>()

const emit = defineEmits<{
  (event: 'saved', path: string): void
  (event: 'back-to-files'): void
}>()

const mode = ref<'diff' | 'edit'>('diff')
const loadingFile = ref(false)
const savingFile = ref(false)
const fileError = ref('')
const conflictError = ref(false)
const savedContent = ref('')
const draftContent = ref('')
const fileSha256 = ref('')
const fileLineEnding = ref<'lf' | 'crlf'>('lf')

const activeEditLine = ref<number | null>(null)
const inlineLineEdits = ref<Record<number, string>>({})

const paneRef = ref<HTMLElement | null>(null)
const editorRef = ref<HTMLTextAreaElement | null>(null)
const gutterRef = ref<HTMLElement | null>(null)

const patches = computed(() => {
  if (!props.diff || !props.diff.patch) return []
  return parseFilePatches(props.diff.patch, props.diff.path)
})

const inlineEditCount = computed(() => Object.keys(inlineLineEdits.value).length)
const hasInlineEdits = computed(() => inlineEditCount.value > 0)
const isFullEditDirty = computed(() => mode.value === 'edit' && draftContent.value !== savedContent.value)
const isDirty = computed(() => (mode.value === 'diff' ? hasInlineEdits.value : isFullEditDirty.value))

const canInlineEditInDiff = computed(
  () => Boolean(props.diff?.editable) && !(props.selected?.scope === 'staged' && props.hasParallelUnstaged),
)

const lineCount = computed(() => Math.max(1, draftContent.value.split('\n').length))
const scopeLabel = computed(() => {
  if (!props.selected) return ''
  if (props.selected.scope === 'staged') {
    return (props.vcs ?? 'git') === 'git' ? t('git.scopeStaged') : t('git.scopePending')
  }
  if (props.selected.scope === 'untracked') return t('git.scopeUntracked')
  return t('git.scopeUnstaged')
})

const editDisabledReason = computed(() => {
  const reason = props.diff?.not_editable_reason
  if (!reason) return ''
  if (reason === 'binary') return t('git.notEditableBinary')
  if (reason === 'too_large') return t('git.notEditableTooLarge')
  if (reason === 'deleted') return t('git.notEditableDeleted')
  return t('git.notEditableGeneral')
})

function resetFileState() {
  mode.value = 'diff'
  fileError.value = ''
  conflictError.value = false
  savedContent.value = ''
  draftContent.value = ''
  fileSha256.value = ''
  activeEditLine.value = null
  inlineLineEdits.value = {}
}

watch(
  () => [props.selected?.path, props.selected?.scope],
  () => {
    resetFileState()
  },
)

async function ensureFileLoaded(force = false): Promise<boolean> {
  const file = props.selected
  if (!file || !props.diff?.editable) return false
  if (!force && fileSha256.value) return true
  loadingFile.value = true
  fileError.value = ''
  conflictError.value = false
  try {
    const res = await readNodeGitFile(props.nodeId, props.graphId, file.path, props.vcs ?? 'git')
    savedContent.value = res.content
    draftContent.value = res.content
    fileSha256.value = res.sha256
    fileLineEnding.value = res.line_ending
    if (force) {
      inlineLineEdits.value = {}
      activeEditLine.value = null
    }
    return true
  } catch (error) {
    fileError.value = appErrorMessage(error, t('git.loadFileFailed'))
    return false
  } finally {
    loadingFile.value = false
  }
}

async function openFullEditMode() {
  if (!props.diff?.editable) return
  const loaded = await ensureFileLoaded()
  if (!loaded) return
  draftContent.value = hasInlineEdits.value
    ? applyLineEdits(savedContent.value, inlineLineEdits.value)
    : savedContent.value
  activeEditLine.value = null
  mode.value = 'edit'
  await nextTick()
  editorRef.value?.focus()
}

function switchToDiff() {
  mode.value = 'diff'
  fileError.value = ''
  conflictError.value = false
}

async function onDiffLineClick(payload: { path: string; lineNumber: number; text: string }) {
  if (!canInlineEditInDiff.value) return
  const loaded = await ensureFileLoaded()
  if (!loaded) return
  activeEditLine.value = payload.lineNumber
}

function onUpdateInlineLine(payload: { lineNumber: number; text: string }) {
  inlineLineEdits.value = pruneUnchangedLineEdits(savedContent.value, {
    ...inlineLineEdits.value,
    [payload.lineNumber]: payload.text,
  })
}

function onFinishInlineLineEdit() {
  activeEditLine.value = null
}

function discardInlineEdits() {
  inlineLineEdits.value = {}
  activeEditLine.value = null
  fileError.value = ''
  conflictError.value = false
}

async function saveActiveEdits() {
  const file = props.selected
  if (!file || savingFile.value || !fileSha256.value) return
  const contentToSave = mode.value === 'diff'
    ? applyLineEdits(savedContent.value, inlineLineEdits.value)
    : draftContent.value
  if (contentToSave === savedContent.value) return

  savingFile.value = true
  fileError.value = ''
  conflictError.value = false
  try {
    const res = await writeNodeGitFile(props.nodeId, props.graphId, {
      path: file.path,
      content: contentToSave,
      expected_sha256: fileSha256.value,
      vcs: props.vcs ?? 'git',
    })
    savedContent.value = res.content
    draftContent.value = res.content
    fileSha256.value = res.sha256
    fileLineEnding.value = res.line_ending
    inlineLineEdits.value = {}
    activeEditLine.value = null
    emit('saved', file.path)
  } catch (error) {
    if (error instanceof ApiHttpError && error.status === 409) {
      conflictError.value = true
    }
    fileError.value = appErrorMessage(error, t('git.saveFileFailed'))
  } finally {
    savingFile.value = false
  }
}

async function reloadAfterConflict() {
  await ensureFileLoaded(true)
}

function onEditorKeydown(event: KeyboardEvent) {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
    event.preventDefault()
    if (isFullEditDirty.value) void saveActiveEdits()
    return
  }
  if (event.key === 'Tab') {
    event.preventDefault()
    const el = editorRef.value
    if (!el) return
    const start = el.selectionStart
    const end = el.selectionEnd
    const value = draftContent.value
    draftContent.value = `${value.slice(0, start)}  ${value.slice(end)}`
    void nextTick(() => {
      el.setSelectionRange(start + 2, start + 2)
    })
  }
}

function onGlobalKeydown(event: KeyboardEvent) {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
    if (mode.value === 'diff' && hasInlineEdits.value) {
      event.preventDefault()
      void saveActiveEdits()
    }
  }
}

function syncGutterScroll() {
  if (gutterRef.value && editorRef.value) {
    gutterRef.value.scrollTop = editorRef.value.scrollTop
  }
}

onMounted(() => {
  window.addEventListener('keydown', onGlobalKeydown)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onGlobalKeydown)
})

function resolveContextMenuTarget(event: MouseEvent, container: HTMLElement) {
  if (!props.selected) return null
  return resolveGitDiffContextTarget({
    event,
    container,
    mode: mode.value,
    patches: patches.value,
    filePath: props.selected.path,
    lineEdits: inlineLineEdits.value,
    changeDefaultPrompt: t('git.askAiDefaultPromptChange'),
    codeDefaultPrompt: t('git.askAiDefaultPromptCode'),
  })
}

defineExpose({
  hasUnsavedChanges: () => isDirty.value,
  isEditingInline: () => activeEditLine.value !== null,
  openFullEditMode,
})
</script>

<template>
  <section ref="paneRef" class="git-main-pane">
    <div v-if="!selected" class="git-main-empty">
      <p>{{ t('git.selectFileHint') }}</p>
    </div>

    <template v-else>
      <header class="git-main-header">
        <ActionButton compact class="git-mobile-back-btn" @click="emit('back-to-files')">
          ‹ {{ t('git.filesTab') }}
        </ActionButton>
        <div class="git-selected-title">
          <strong :title="selected.path">{{ selected.path }}</strong>
          <span class="git-scope-pill">{{ scopeLabel }}</span>
          <span v-if="isDirty" class="git-dirty-pill">{{ t('git.unsaved') }}</span>
        </div>
        <div class="git-mode-controls">
          <template v-if="mode === 'diff' && hasInlineEdits">
            <ActionButton compact :disabled="savingFile" @click="discardInlineEdits">
              {{ t('git.resetInlineEdits') }}
            </ActionButton>
            <ActionButton variant="primary" compact :disabled="savingFile" @click="saveActiveEdits">
              {{ savingFile ? t('common.saving') : t('git.saveWithShortcut') }}
            </ActionButton>
          </template>
          <div class="git-mode-switch" role="tablist">
            <button
              type="button"
              role="tab"
              :aria-selected="mode === 'diff'"
              :class="['git-mode-btn', mode === 'diff' && 'is-active']"
              @click="switchToDiff"
            >
              {{ t('git.diffMode') }}
            </button>
            <button
              type="button"
              role="tab"
              :aria-selected="mode === 'edit'"
              :class="['git-mode-btn', mode === 'edit' && 'is-active']"
              :disabled="!diff?.editable"
              :title="diff?.editable ? t('git.editModeHint') : editDisabledReason"
              @click="openFullEditMode"
            >
              {{ t('git.editMode') }}
            </button>
          </div>
          <ActionButton
            v-if="mode === 'edit'"
            variant="primary"
            compact
            :disabled="savingFile || loadingFile || !isFullEditDirty"
            @click="saveActiveEdits"
          >
            {{ savingFile ? t('common.saving') : t('common.save') }}
          </ActionButton>
        </div>
      </header>

      <div v-if="mode === 'diff'" class="git-diff-body">
        <div v-if="fileError" class="git-inline-error" role="alert">
          <span>{{ fileError }}</span>
          <ActionButton v-if="conflictError" compact @click="reloadAfterConflict">
            {{ t('git.reloadFile') }}
          </ActionButton>
        </div>
        <div v-if="loadingDiff" class="git-status-note">{{ t('common.loading') }}</div>
        <div v-else-if="diffError" class="git-inline-error" role="alert">{{ diffError }}</div>
        <div v-else-if="diff?.is_binary" class="git-status-note">{{ t('git.binaryDiffNotice') }}</div>
        <template v-else>
          <div v-if="diff?.truncated" class="git-warning-strip">{{ t('git.diffTruncatedNotice') }}</div>
          <div v-if="canInlineEditInDiff" class="git-tip-strip">{{ t('git.clickLineToEdit') }}</div>
          <div v-else-if="diff?.editable && selected.scope === 'staged' && hasParallelUnstaged" class="git-tip-strip">
            {{ t('git.stagedInlineEditHint') }}
          </div>
          <ResponseFileDiff
            v-if="patches.length"
            :patches="patches"
            :inline-editable="canInlineEditInDiff"
            :active-edit-line="activeEditLine"
            :line-edits="inlineLineEdits"
            @line-click="onDiffLineClick"
            @update-line="onUpdateInlineLine"
            @finish-line-edit="onFinishInlineLineEdit"
            @save-edits="saveActiveEdits"
          />
          <div v-else class="git-status-note">{{ t('memory.file.noLineChanges') }}</div>
        </template>
      </div>

      <div v-else class="git-editor-body">
        <div v-if="nodeWorking" class="git-warning-strip">
          {{ t('git.workingEditWarning') }}
        </div>
        <div v-if="fileError" class="git-inline-error" role="alert">
          <span>{{ fileError }}</span>
          <ActionButton v-if="conflictError" compact @click="reloadAfterConflict">
            {{ t('git.reloadFile') }}
          </ActionButton>
        </div>
        <div v-if="loadingFile" class="git-status-note">{{ t('common.loading') }}</div>
        <div v-else class="git-code-editor">
          <div ref="gutterRef" class="git-editor-gutter" aria-hidden="true">
            <div v-for="n in lineCount" :key="n" class="git-editor-line-num">{{ n }}</div>
          </div>
          <textarea
            ref="editorRef"
            v-model="draftContent"
            class="git-editor-textarea"
            spellcheck="false"
            wrap="off"
            :aria-label="selected.path"
            @scroll="syncGutterScroll"
            @keydown="onEditorKeydown"
          />
        </div>
      </div>
    </template>

    <MessageSelectionSendHost
      :container="paneRef"
      :graph-id="graphId"
      :node-id="nodeId"
      allow-editable
      :resolve-target="resolveContextMenuTarget"
    />
  </section>
</template>
