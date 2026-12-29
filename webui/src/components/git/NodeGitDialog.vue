<script setup lang="ts">
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, provide, ref, watch } from 'vue'
import {
  getNodeGitDiff,
  getNodeGitStatus,
  runNodeGitAction,
  type GitDiffResponse,
  type GitHistoryCommit,
  type GitStatusResponse,
} from '../../api/git'
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import DialogCloseButton from '../DialogCloseButton.vue'
import { SelectionSideChatOpenKey, type SelectionSideChatRequest } from '../selectionSend'
import GitCommitDetailPane from './GitCommitDetailPane.vue'
import GitConfirmOverlay, { type GitPendingConfirm } from './GitConfirmOverlay.vue'
import GitDiffEditorPane from './GitDiffEditorPane.vue'
import GitFileListPane from './GitFileListPane.vue'
import GitHistoryPane from './GitHistoryPane.vue'
import GitRemoteUrlOverlay from './GitRemoteUrlOverlay.vue'
import type { GitFileSelection } from './types'
import { useGitHistory } from './useGitHistory'

const SelectionSideChatPanel = defineAsyncComponent(() => import('../SelectionSideChatPanel.vue'))

const props = defineProps<{
  nodeId: string
  graphId: string
  nodeName: string
}>()

const emit = defineEmits<{
  (event: 'close'): void
}>()

const status = ref<GitStatusResponse | null>(null)
const loadingStatus = ref(false)
const actionBusy = ref(false)
const activeAction = ref('')
const errorMessage = ref('')
const feedbackMessage = ref('')
const feedbackOutput = ref('')
const commitMessage = ref('')

const selectedFile = ref<GitFileSelection | null>(null)
const diffData = ref<GitDiffResponse | null>(null)
const loadingDiff = ref(false)
const diffError = ref('')
const mobilePane = ref<'files' | 'diff'>('files')
const fileListRef = ref<InstanceType<typeof GitFileListPane> | null>(null)
const diffEditorRef = ref<InstanceType<typeof GitDiffEditorPane> | null>(null)
const pendingConfirm = ref<GitPendingConfirm | null>(null)
const remoteUrlDialogOpen = ref(false)
const remoteUrlError = ref('')
const historyExpanded = ref(true)
const sideChatRequest = ref<SelectionSideChatRequest | null>(null)
let sideChatNonce = 0

provide(SelectionSideChatOpenKey, request => {
  sideChatRequest.value = { ...request, nonce: ++sideChatNonce }
})

const history = useGitHistory({
  nodeId: () => props.nodeId,
  graphId: () => props.graphId,
})
const inspectingCommit = computed(() => Boolean(history.selectedCommitHash.value))

let diffRequestVersion = 0

const isWorking = computed(() => status.value?.node_working === true)
const isRemote = computed(() => status.value?.remote_enabled === true)
const branchLabel = computed(() => {
  if (!status.value?.is_repo) return ''
  return status.value.branch || '(HEAD)'
})
const totalChangedCount = computed(() => status.value?.entries.length ?? 0)
const currentRemoteTitle = computed(() => {
  const name = status.value?.remote_name
  const url = status.value?.remote_url
  if (name && url) return `${name}: ${url}`
  return t('git.changeRemoteUrl')
})
const selectedHasParallelUnstaged = computed(() => {
  const current = selectedFile.value
  if (!current || !status.value) return false
  const entry = status.value.entries.find((item) => item.path === current.path)
  return Boolean(entry?.unstaged || entry?.conflicted)
})

function pickFallbackSelection(nextStatus: GitStatusResponse): GitFileSelection | null {
  const current = selectedFile.value
  if (current) {
    const match = nextStatus.entries.find((entry) => {
      if (entry.path !== current.path) return false
      if (current.scope === 'staged') return entry.staged && !entry.conflicted
      if (current.scope === 'untracked') return entry.untracked
      return entry.unstaged || entry.conflicted
    })
    if (match) return current
  }
  const first = nextStatus.entries[0]
  if (!first) return null
  if (first.conflicted) return { path: first.path, scope: 'unstaged', statusCode: 'U', conflicted: true }
  if (first.unstaged) return { path: first.path, scope: 'unstaged', statusCode: first.worktree_status || 'M', originalPath: first.original_path }
  if (first.untracked) return { path: first.path, scope: 'untracked', statusCode: '?' }
  if (first.staged) return { path: first.path, scope: 'staged', statusCode: first.index_status || 'M', originalPath: first.original_path }
  return null
}

async function loadStatus(options?: { keepFeedback?: boolean }) {
  loadingStatus.value = true
  errorMessage.value = ''
  if (!options?.keepFeedback) {
    feedbackMessage.value = ''
    feedbackOutput.value = ''
  }
  try {
    const next = await getNodeGitStatus(props.nodeId, props.graphId)
    status.value = next
    if (next.is_repo) {
      const nextSelection = pickFallbackSelection(next)
      selectedFile.value = nextSelection
      if (nextSelection) await loadDiff(nextSelection)
      else {
        diffData.value = null
        diffError.value = ''
      }
      void history.loadHistory()
    } else {
      selectedFile.value = null
      diffData.value = null
      history.resetHistory()
    }
  } catch (error) {
    errorMessage.value = appErrorMessage(error, t('git.loadStatusFailed'))
  } finally {
    loadingStatus.value = false
  }
}

async function loadDiff(file: GitFileSelection) {
  const version = ++diffRequestVersion
  loadingDiff.value = true
  diffError.value = ''
  try {
    const res = await getNodeGitDiff(props.nodeId, props.graphId, file.path, file.scope)
    if (version !== diffRequestVersion) return
    diffData.value = res
  } catch (error) {
    if (version !== diffRequestVersion) return
    diffData.value = null
    diffError.value = appErrorMessage(error, t('git.loadDiffFailed'))
  } finally {
    if (version === diffRequestVersion) loadingDiff.value = false
  }
}

function selectFileImmediate(file: GitFileSelection) {
  history.clearSelectedCommit()
  selectedFile.value = file
  mobilePane.value = 'diff'
  void loadDiff(file)
}

function handleSelectFile(file: GitFileSelection) {
  if (!inspectingCommit.value && selectedFile.value?.path === file.path && selectedFile.value?.scope === file.scope) {
    mobilePane.value = 'diff'
    return
  }
  if (!inspectingCommit.value && diffEditorRef.value?.hasUnsavedChanges()) {
    pendingConfirm.value = { kind: 'switch-unsaved', file }
    return
  }
  selectFileImmediate(file)
}

function selectCommitImmediate(commit: GitHistoryCommit) {
  mobilePane.value = 'diff'
  void history.selectCommit(commit)
}

function handleSelectCommit(commit: GitHistoryCommit) {
  if (history.selectedCommitHash.value === commit.hash) {
    mobilePane.value = 'diff'
    return
  }
  if (!inspectingCommit.value && diffEditorRef.value?.hasUnsavedChanges()) {
    pendingConfirm.value = { kind: 'switch-commit-unsaved', commit }
    return
  }
  selectCommitImmediate(commit)
}

function returnToWorkingTree() {
  history.clearSelectedCommit()
  if (!selectedFile.value && status.value?.is_repo) {
    const fallback = pickFallbackSelection(status.value)
    selectedFile.value = fallback
    if (fallback) void loadDiff(fallback)
  }
}

async function applyAction(
  action: 'stage' | 'unstage' | 'discard' | 'commit' | 'fetch' | 'pull' | 'push',
  payload: Record<string, unknown> = {},
) {
  if (actionBusy.value) return
  actionBusy.value = true
  activeAction.value = action
  errorMessage.value = ''
  feedbackMessage.value = ''
  feedbackOutput.value = ''
  try {
    const res = await runNodeGitAction(props.nodeId, props.graphId, { action, ...payload })
    feedbackMessage.value = res.summary || t('git.actionSucceeded')
    feedbackOutput.value = [res.stdout, res.stderr].filter((s) => s && s.trim()).join('\n').trim()
    if (action === 'commit') commitMessage.value = ''
    if (res.status) {
      status.value = res.status
      const nextSelection = pickFallbackSelection(res.status)
      selectedFile.value = nextSelection
      if (nextSelection) await loadDiff(nextSelection)
      else {
        diffData.value = null
        diffError.value = ''
      }
      if (action === 'commit' || action === 'fetch' || action === 'pull' || action === 'push') {
        void history.loadHistory()
      }
    } else {
      await loadStatus({ keepFeedback: true })
    }
  } catch (error) {
    errorMessage.value = appErrorMessage(error, t('git.actionFailed'))
  } finally {
    actionBusy.value = false
    activeAction.value = ''
  }
}

function requestDiscard(file: GitFileSelection) {
  pendingConfirm.value = { kind: 'discard', file }
}

function requestPull() {
  if (isWorking.value) {
    pendingConfirm.value = { kind: 'pull' }
    return
  }
  void applyAction('pull')
}

function openRemoteUrlDialog() {
  if (actionBusy.value) return
  remoteUrlError.value = ''
  remoteUrlDialogOpen.value = true
}

function closeRemoteUrlDialog() {
  if (actionBusy.value) return
  remoteUrlDialogOpen.value = false
  remoteUrlError.value = ''
}

async function saveRemoteUrl(payload: { remoteName: string; remoteUrl: string }) {
  if (actionBusy.value) return
  actionBusy.value = true
  activeAction.value = 'set_remote_url'
  remoteUrlError.value = ''
  errorMessage.value = ''
  feedbackMessage.value = ''
  feedbackOutput.value = ''
  try {
    const res = await runNodeGitAction(props.nodeId, props.graphId, {
      action: 'set_remote_url',
      remote_name: payload.remoteName,
      remote_url: payload.remoteUrl,
    })
    remoteUrlDialogOpen.value = false
    feedbackMessage.value = res.summary || t('git.remoteUrlSaved')
    feedbackOutput.value = [res.stdout, res.stderr].filter((s) => s && s.trim()).join('\n').trim()
    if (res.status) {
      status.value = res.status
    } else {
      await loadStatus({ keepFeedback: true })
    }
  } catch (error) {
    remoteUrlError.value = appErrorMessage(error, t('git.actionFailed'))
  } finally {
    actionBusy.value = false
    activeAction.value = ''
  }
}

async function confirmPendingAction() {
  const pending = pendingConfirm.value
  if (!pending) return
  pendingConfirm.value = null
  if (pending.kind === 'discard') {
    await applyAction('discard', { path: pending.file.path, scope: pending.file.scope })
  } else if (pending.kind === 'pull') {
    await applyAction('pull')
  } else if (pending.kind === 'close-unsaved') {
    emit('close')
  } else if (pending.kind === 'switch-unsaved') {
    selectFileImmediate(pending.file)
  } else if (pending.kind === 'switch-commit-unsaved') {
    selectCommitImmediate(pending.commit)
  }
}

function onFileSaved() {
  feedbackMessage.value = t('git.fileSaved')
  feedbackOutput.value = ''
  void loadStatus({ keepFeedback: true })
}

function onPathCopied() {
  feedbackMessage.value = t('git.pathCopied')
  feedbackOutput.value = ''
}

function onCommitHashCopied() {
  feedbackMessage.value = t('git.commitHashCopied')
  feedbackOutput.value = ''
}

function requestClose() {
  if (actionBusy.value) return
  if (diffEditorRef.value?.hasUnsavedChanges()) {
    pendingConfirm.value = { kind: 'close-unsaved' }
    return
  }
  emit('close')
}

function isEditableElement(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false
  const tag = target.tagName
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable
}

function onKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape') {
    if (remoteUrlDialogOpen.value) {
      event.preventDefault()
      closeRemoteUrlDialog()
      return
    }
    if (pendingConfirm.value) {
      event.preventDefault()
      pendingConfirm.value = null
      return
    }
    if (diffEditorRef.value?.isEditingInline()) return
    if (sideChatRequest.value) {
      event.preventDefault()
      sideChatRequest.value = null
      return
    }
    event.preventDefault()
    requestClose()
    return
  }

  if (
    (event.key === 'ArrowDown' || event.key === 'ArrowUp')
    && !event.altKey
    && !event.ctrlKey
    && !event.metaKey
    && !event.shiftKey
  ) {
    if (
      remoteUrlDialogOpen.value
      || pendingConfirm.value
      || inspectingCommit.value
      || fileListRef.value?.hasContextMenu()
      || diffEditorRef.value?.isEditingInline()
      || isEditableElement(event.target)
      || isEditableElement(document.activeElement)
    ) {
      return
    }
    if (status.value?.is_repo && status.value.entries.length > 0) {
      event.preventDefault()
      fileListRef.value?.stepSelection(event.key === 'ArrowDown' ? 1 : -1)
    }
  }
}

watch(() => [props.nodeId, props.graphId], () => {
  remoteUrlDialogOpen.value = false
  remoteUrlError.value = ''
  sideChatRequest.value = null
  history.resetHistory()
  void loadStatus()
})

onMounted(() => {
  window.addEventListener('keydown', onKeydown)
  void loadStatus()
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
})
</script>

<template>
  <Teleport to="body">
    <div class="git-dialog-backdrop" @mousedown.self="requestClose">
      <section :class="['git-dialog', sideChatRequest && 'has-side-chat']" role="dialog" aria-modal="true" :aria-label="t('git.dialogTitle')">
        <header class="git-dialog-header">
          <div class="git-dialog-identity">
            <div class="git-dialog-title-row">
              <h2>{{ t('git.dialogTitle') }}</h2>
              <span class="git-node-pill">{{ nodeName }}</span>
              <span v-if="isRemote" class="git-remote-pill">{{ t('git.remoteBadge') }}</span>
              <span v-if="branchLabel" class="git-branch-pill">
                <span>{{ branchLabel }}</span>
                <span v-if="status && status.ahead > 0" class="git-ab-ahead">↑{{ status.ahead }}</span>
                <span v-if="status && status.behind > 0" class="git-ab-behind">↓{{ status.behind }}</span>
              </span>
              <span v-if="status?.merging" class="git-state-warn">{{ t('git.mergingBadge') }}</span>
              <span v-if="status?.rebasing" class="git-state-warn">{{ t('git.rebasingBadge') }}</span>
            </div>
            <div v-if="status?.repo_root || status?.workspace_path" class="git-dialog-path" :title="status.repo_root || status.workspace_path">
              {{ status.repo_root || status.workspace_path }}
            </div>
          </div>

          <div class="git-dialog-toolbar">
            <ActionButton compact :disabled="loadingStatus || actionBusy" @click="loadStatus()">
              {{ loadingStatus ? t('common.loading') : t('git.refresh') }}
            </ActionButton>
            <template v-if="status?.is_repo">
              <ActionButton compact :disabled="actionBusy" :title="currentRemoteTitle" @click="openRemoteUrlDialog">
                {{ t('git.changeRemoteUrl') }}
              </ActionButton>
              <ActionButton compact :disabled="actionBusy" @click="applyAction('fetch')">
                {{ activeAction === 'fetch' ? t('git.fetching') : t('git.fetch') }}
              </ActionButton>
              <ActionButton compact :disabled="actionBusy" @click="requestPull">
                {{ activeAction === 'pull' ? t('git.pulling') : t('git.pull') }}
              </ActionButton>
              <ActionButton variant="primary" compact :disabled="actionBusy" @click="applyAction('push')">
                {{ activeAction === 'push' ? t('git.pushing') : t('git.push') }}
              </ActionButton>
            </template>
            <DialogCloseButton :aria-label="t('common.close')" @click="requestClose" />
          </div>
        </header>

        <div v-if="isWorking" class="git-banner git-banner-warn" role="status">
          {{ t('git.nodeWorkingBanner') }}
        </div>

        <div v-if="errorMessage" class="git-banner git-banner-error" role="alert">
          <div class="git-banner-content">
            <pre class="git-banner-pre">{{ errorMessage }}</pre>
          </div>
          <button type="button" class="git-banner-dismiss" :aria-label="t('common.close')" @click="errorMessage = ''">×</button>
        </div>

        <div v-else-if="feedbackMessage" class="git-banner git-banner-info" role="status">
          <div class="git-banner-content">
            <strong>{{ feedbackMessage }}</strong>
            <pre v-if="feedbackOutput" class="git-banner-pre">{{ feedbackOutput }}</pre>
          </div>
          <button type="button" class="git-banner-dismiss" :aria-label="t('common.close')" @click="feedbackMessage = ''; feedbackOutput = ''">×</button>
        </div>

        <div v-if="status?.is_repo" class="git-mobile-tabs" role="tablist">
          <button
            type="button"
            role="tab"
            :aria-selected="mobilePane === 'files'"
            :class="['git-mobile-tab', mobilePane === 'files' && 'is-active']"
            @click="mobilePane = 'files'"
          >
            {{ t('git.filesTabWithCount', { count: totalChangedCount }) }}
          </button>
          <button
            type="button"
            role="tab"
            :aria-selected="mobilePane === 'diff'"
            :class="['git-mobile-tab', mobilePane === 'diff' && 'is-active']"
            @click="mobilePane = 'diff'"
          >
            {{ t('git.diffTab') }}
          </button>
        </div>

        <div v-if="loadingStatus && !status" class="git-empty-state">
          {{ t('common.loading') }}
        </div>

        <div v-else-if="status && !status.is_repo" class="git-empty-state">
          <strong>{{ t('git.notAGitRepo') }}</strong>
          <p>{{ status.workspace_path }}</p>
        </div>

        <div v-else-if="status?.is_repo" :class="['git-workspace-body', `mobile-pane-${mobilePane}`]">
          <GitFileListPane
            ref="fileListRef"
            :entries="status.entries"
            :selected="inspectingCommit ? null : selectedFile"
            :busy="actionBusy"
            :commit-message="commitMessage"
            :committing="activeAction === 'commit'"
            @update:commit-message="commitMessage = $event"
            @select="handleSelectFile"
            @stage="applyAction('stage', { paths: $event })"
            @stage-all="applyAction('stage', { all: true })"
            @unstage="applyAction('unstage', { paths: $event })"
            @unstage-all="applyAction('unstage', { all: true })"
            @discard="requestDiscard"
            @commit="applyAction('commit', { message: commitMessage })"
            @copied="onPathCopied"
          >
            <template #history>
              <GitHistoryPane
                :commits="history.commits.value"
                :selected-hash="history.selectedCommitHash.value"
                :loading="history.loadingHistory.value"
                :loading-more="history.loadingMoreHistory.value"
                :has-more="history.hasMore.value"
                :error="history.historyError.value"
                :expanded="historyExpanded"
                @toggle="historyExpanded = !historyExpanded"
                @select="handleSelectCommit"
                @load-more="history.loadMoreHistory()"
              />
            </template>
          </GitFileListPane>
          <GitCommitDetailPane
            v-if="inspectingCommit"
            :node-id="nodeId"
            :graph-id="graphId"
            :detail="history.commitDetail.value"
            :loading="history.loadingCommitDetail.value"
            :error="history.commitDetailError.value"
            :can-return-to-working-tree="totalChangedCount > 0"
            @back-to-files="mobilePane = 'files'"
            @return-working-tree="returnToWorkingTree"
            @hash-copied="onCommitHashCopied"
          />
          <GitDiffEditorPane
            v-else
            ref="diffEditorRef"
            :node-id="nodeId"
            :graph-id="graphId"
            :selected="selectedFile"
            :diff="diffData"
            :loading-diff="loadingDiff"
            :diff-error="diffError"
            :node-working="isWorking"
            :has-parallel-unstaged="selectedHasParallelUnstaged"
            @saved="onFileSaved"
            @back-to-files="mobilePane = 'files'"
          />
          <SelectionSideChatPanel
            v-if="sideChatRequest"
            :request="sideChatRequest"
            @close="sideChatRequest = null"
          />
        </div>

        <GitConfirmOverlay
          v-if="pendingConfirm"
          :pending="pendingConfirm"
          :is-working="isWorking"
          @cancel="pendingConfirm = null"
          @confirm="confirmPendingAction"
        />

        <GitRemoteUrlOverlay
          v-if="remoteUrlDialogOpen"
          :remotes="status?.remotes ?? []"
          :active-remote-name="status?.remote_name ?? ''"
          :active-remote-url="status?.remote_url ?? ''"
          :saving="activeAction === 'set_remote_url'"
          :error="remoteUrlError"
          @cancel="closeRemoteUrlDialog"
          @save="saveRemoteUrl"
        />
      </section>
    </div>
  </Teleport>
</template>

<style src="./nodeGitDialog.css"></style>
<style src="./gitHistory.css"></style>
