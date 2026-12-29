<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import {
  getNodeGitCommitDiff,
  type GitCommitDetailResponse,
  type GitCommitFileEntry,
  type GitDiffResponse,
  type ResolvedVcsProvider,
} from '../../api/git'
import { appErrorMessage } from '../../appErrorMessage'
import { copyText } from '../../clipboard'
import { t } from '../../i18n'
import { parseFilePatches } from '../../utils/responseMetadataDiff'
import ActionButton from '../ActionButton.vue'
import MessageSelectionSendHost from '../MessageSelectionSendHost.vue'
import ResponseFileDiff from '../ResponseFileDiff.vue'
import { resolveGitDiffContextTarget } from './gitDiffSelection'
import { formatCommitTimestamp } from './gitHistoryGraph'
import {
  clampNumber,
  DEFAULT_COMMIT_FILES_HEIGHT,
  MAX_COMMIT_FILES_HEIGHT,
  MIN_COMMIT_FILES_HEIGHT,
  readGitCommitFilesHeight,
  saveGitCommitFilesHeight,
  startPointerResize,
} from './gitLayoutResize'

const props = defineProps<{
  nodeId: string
  graphId: string
  vcs?: ResolvedVcsProvider
  detail: GitCommitDetailResponse | null
  loading: boolean
  error: string
  canReturnToWorkingTree?: boolean
}>()

const emit = defineEmits<{
  (event: 'back-to-files'): void
  (event: 'return-working-tree'): void
  (event: 'hash-copied'): void
}>()

const paneRef = ref<HTMLElement | null>(null)
const filesListRef = ref<HTMLElement | null>(null)
const commitFilesHeight = ref(readGitCommitFilesHeight())
const resizingFiles = ref(false)
let stopFilesResize: (() => void) | null = null

const selectedFile = ref<GitCommitFileEntry | null>(null)
const diffData = ref<GitDiffResponse | null>(null)
const loadingDiff = ref(false)
const diffError = ref('')
let diffVersion = 0

const patches = computed(() => {
  if (!diffData.value?.patch) return []
  return parseFilePatches(diffData.value.patch, diffData.value.path)
})

function statusClass(code: string) {
  if (code === 'A') return 'status-added'
  if (code === 'D') return 'status-deleted'
  if (code === 'R' || code === 'C') return 'status-renamed'
  return 'status-modified'
}

function fileDisplayPath(file: GitCommitFileEntry): string {
  if (file.original_path && file.original_path !== file.path) {
    return `${file.original_path} → ${file.path}`
  }
  return file.path
}

async function loadFileDiff(commitHash: string, file: GitCommitFileEntry) {
  const version = ++diffVersion
  loadingDiff.value = true
  diffError.value = ''
  try {
    const res = await getNodeGitCommitDiff(
      props.nodeId,
      props.graphId,
      commitHash,
      file.path,
      file.original_path || '',
      props.vcs ?? 'git',
    )
    if (version !== diffVersion) return
    diffData.value = res
  } catch (error) {
    if (version !== diffVersion) return
    diffData.value = null
    diffError.value = appErrorMessage(error, t('git.loadDiffFailed'))
  } finally {
    if (version === diffVersion) loadingDiff.value = false
  }
}

function selectCommitFile(file: GitCommitFileEntry) {
  if (!props.detail) return
  if (selectedFile.value?.path === file.path && selectedFile.value?.original_path === file.original_path) return
  selectedFile.value = file
  void loadFileDiff(props.detail.hash, file)
}

watch(
  () => props.detail?.hash,
  () => {
    diffVersion += 1
    diffData.value = null
    diffError.value = ''
    const first = props.detail?.files[0] ?? null
    selectedFile.value = first
    if (props.detail && first) {
      void loadFileDiff(props.detail.hash, first)
    }
  },
  { immediate: true },
)

async function copyCommitHash() {
  if (!props.detail?.hash) return
  try {
    await copyText(props.detail.hash)
    emit('hash-copied')
  } catch {
    // Clipboard errors are non-fatal.
  }
}

function startFilesResize(event: PointerEvent) {
  stopFilesResize?.()
  const renderedHeight = filesListRef.value?.offsetHeight || commitFilesHeight.value
  const startHeight = Math.max(MIN_COMMIT_FILES_HEIGHT, Math.min(renderedHeight, commitFilesHeight.value))
  const paneHeight = paneRef.value?.clientHeight || 0
  const dynamicMax = paneHeight > 0
    ? Math.max(MIN_COMMIT_FILES_HEIGHT, Math.min(MAX_COMMIT_FILES_HEIGHT, Math.round(paneHeight * 0.6)))
    : MAX_COMMIT_FILES_HEIGHT
  resizingFiles.value = true
  stopFilesResize = startPointerResize({
    event,
    axis: 'y',
    onMove(delta) {
      commitFilesHeight.value = Math.round(clampNumber(startHeight + delta, MIN_COMMIT_FILES_HEIGHT, dynamicMax))
    },
    onEnd() {
      resizingFiles.value = false
      stopFilesResize = null
      saveGitCommitFilesHeight(commitFilesHeight.value)
    },
  })
}

function resetFilesHeight() {
  commitFilesHeight.value = DEFAULT_COMMIT_FILES_HEIGHT
  saveGitCommitFilesHeight(commitFilesHeight.value)
}

onBeforeUnmount(() => {
  stopFilesResize?.()
  stopFilesResize = null
})

function resolveContextMenuTarget(event: MouseEvent, container: HTMLElement) {
  if (!selectedFile.value) return null
  return resolveGitDiffContextTarget({
    event,
    container,
    mode: 'diff',
    patches: patches.value,
    filePath: selectedFile.value.path,
    changeDefaultPrompt: t('git.askAiDefaultPromptChange'),
    codeDefaultPrompt: t('git.askAiDefaultPromptCode'),
  })
}
</script>

<template>
  <section ref="paneRef" class="git-main-pane git-commit-pane">
    <div v-if="loading && !detail" class="git-status-note">{{ t('common.loading') }}</div>
    <div v-else-if="error && !detail" class="git-diff-body">
      <div class="git-inline-error" role="alert">{{ error }}</div>
    </div>
    <template v-else-if="detail">
      <header class="git-commit-header">
        <div class="git-commit-header-top">
          <ActionButton compact class="git-mobile-back-btn" @click="emit('back-to-files')">
            ‹ {{ t('git.filesTab') }}
          </ActionButton>
          <span class="git-scope-pill">{{ t('git.commitReadonlyBadge') }}</span>
          <button
            type="button"
            class="git-commit-hash-btn"
            :title="t('git.copyCommitHash')"
            @click="copyCommitHash"
          >
            {{ detail.short_hash }}
          </button>
          <span
            v-for="refItem in detail.refs"
            :key="`${refItem.kind}:${refItem.name}`"
            :class="['git-ref-pill', `ref-${refItem.kind}`]"
          >
            {{ refItem.name }}
          </span>
          <div class="git-commit-header-actions">
            <ActionButton
              v-if="canReturnToWorkingTree"
              compact
              @click="emit('return-working-tree')"
            >
              {{ t('git.backToWorkingTree') }}
            </ActionButton>
          </div>
        </div>

        <h3 class="git-commit-subject">{{ detail.subject }}</h3>
        <pre v-if="detail.body" class="git-commit-body">{{ detail.body }}</pre>
        <div class="git-commit-submeta">
          <span v-if="detail.author_name">{{ detail.author_name }}</span>
          <span v-if="detail.authored_at">{{ formatCommitTimestamp(detail.authored_at) }}</span>
          <span>{{ t('git.commitFilesCount', { count: detail.files.length }) }}</span>
        </div>

        <div
          v-if="detail.files.length"
          ref="filesListRef"
          class="git-commit-files"
          :style="{ maxHeight: `${commitFilesHeight}px` }"
          role="listbox"
          :aria-label="t('git.filesTab')"
        >
          <button
            v-for="file in detail.files"
            :key="`${file.status}:${file.original_path || ''}:${file.path}`"
            type="button"
            role="option"
            :aria-selected="selectedFile?.path === file.path"
            :class="['git-commit-file-chip', selectedFile?.path === file.path && 'is-selected']"
            :title="fileDisplayPath(file)"
            @click="selectCommitFile(file)"
          >
            <span :class="['git-status-badge', statusClass(file.status)]">{{ file.status }}</span>
            <span class="git-commit-file-path">{{ fileDisplayPath(file) }}</span>
          </button>
        </div>
      </header>
      <div
        v-if="detail.files.length"
        :class="['git-pane-resizer', 'git-pane-resizer-row', resizingFiles && 'is-active']"
        role="separator"
        aria-orientation="horizontal"
        :aria-label="t('git.resizeCommitFiles')"
        :title="t('git.resizeCommitFiles')"
        @pointerdown="startFilesResize"
        @dblclick="resetFilesHeight"
      />

      <div class="git-diff-body">
        <div v-if="!detail.files.length" class="git-status-note">{{ t('git.commitNoFiles') }}</div>
        <div v-else-if="loadingDiff" class="git-status-note">{{ t('common.loading') }}</div>
        <div v-else-if="diffError" class="git-inline-error" role="alert">{{ diffError }}</div>
        <div v-else-if="diffData?.is_binary" class="git-status-note">{{ t('git.binaryDiffNotice') }}</div>
        <template v-else>
          <div v-if="diffData?.truncated" class="git-warning-strip">{{ t('git.diffTruncatedNotice') }}</div>
          <ResponseFileDiff v-if="patches.length" :patches="patches" />
          <div v-else class="git-status-note">{{ t('memory.file.noLineChanges') }}</div>
        </template>
      </div>
    </template>

    <MessageSelectionSendHost
      :container="paneRef"
      :graph-id="graphId"
      :node-id="nodeId"
      :resolve-target="resolveContextMenuTarget"
    />
  </section>
</template>
