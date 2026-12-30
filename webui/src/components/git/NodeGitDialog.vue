<script setup lang="ts">
import { computed, defineAsyncComponent, nextTick, onBeforeUnmount, onMounted, provide, ref, watch } from 'vue'
import {
  getNodeGitDiff,
  getNodeGitStatus,
  runNodeGitAction,
  type GitDiffResponse,
  type GitHistoryCommit,
  type GitStatusResponse,
  type PerforceConnectionConfig,
  type ResolvedVcsProvider,
  type VcsProvider,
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
import GitP4ConfigOverlay from './GitP4ConfigOverlay.vue'
import GitRemoteUrlOverlay from './GitRemoteUrlOverlay.vue'
import type { GitCopyKind, GitIgnoreRequest } from './gitFileActions'
import {
  clampNumber,
  DEFAULT_SIDEBAR_WIDTH,
  MAX_SIDEBAR_WIDTH,
  MIN_SIDEBAR_WIDTH,
  readGitSidebarWidth,
  saveGitSidebarWidth,
  startPointerResize,
} from './gitLayoutResize'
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
const workspaceBodyRef = ref<HTMLElement | null>(null)
const sidebarWidth = ref(readGitSidebarWidth())
const resizingSidebar = ref(false)
let stopSidebarResize: (() => void) | null = null

const sidebarStyle = computed(() => ({
  '--git-sidebar-width': `${sidebarWidth.value}px`,
}))

function startSidebarResize(event: PointerEvent) {
  stopSidebarResize?.()
  const startWidth = sidebarWidth.value
  const containerWidth = workspaceBodyRef.value?.clientWidth || 0
  const dynamicMax = containerWidth > 0
    ? Math.max(MIN_SIDEBAR_WIDTH, Math.min(MAX_SIDEBAR_WIDTH, Math.round(containerWidth - 320)))
    : MAX_SIDEBAR_WIDTH
  resizingSidebar.value = true
  stopSidebarResize = startPointerResize({
    event,
    axis: 'x',
    onMove(delta) {
      sidebarWidth.value = Math.round(clampNumber(startWidth + delta, MIN_SIDEBAR_WIDTH, dynamicMax))
    },
    onEnd() {
      resizingSidebar.value = false
      stopSidebarResize = null
      saveGitSidebarWidth(sidebarWidth.value)
    },
  })
}

function resetSidebarWidth() {
  sidebarWidth.value = DEFAULT_SIDEBAR_WIDTH
  saveGitSidebarWidth(sidebarWidth.value)
}
const pendingConfirm = ref<GitPendingConfirm | null>(null)
const remoteUrlDialogOpen = ref(false)
const remoteUrlError = ref('')
const p4ConfigDialogOpen = ref(false)
const p4ConfigError = ref('')
const historyExpanded = ref(true)
const sideChatRequest = ref<SelectionSideChatRequest | null>(null)
let sideChatNonce = 0

const VCS_OPTIONS: ResolvedVcsProvider[] = ['git', 'svn', 'perforce']

function vcsStorageKey(graphId: string, nodeId: string): string {
  return `agentpark:vcs-provider:${graphId}:${nodeId}`
}

function readSavedVcs(graphId: string, nodeId: string): VcsProvider {
  if (typeof window === 'undefined') return 'auto'
  try {
    const raw = window.localStorage.getItem(vcsStorageKey(graphId, nodeId))
    if (raw === 'git' || raw === 'svn' || raw === 'perforce') return raw
  } catch {
    // Storage is optional.
  }
  return 'auto'
}

function saveSelectedVcs(graphId: string, nodeId: string, vcs: ResolvedVcsProvider) {
  if (typeof window === 'undefined') return
  try {
    window.localStorage.setItem(vcsStorageKey(graphId, nodeId), vcs)
  } catch {
    // Storage is optional.
  }
}

const requestedVcs = ref<VcsProvider>(readSavedVcs(props.graphId, props.nodeId))
const activeVcs = computed<ResolvedVcsProvider>(() => {
  if (status.value?.vcs) return status.value.vcs
  if (requestedVcs.value !== 'auto') return requestedVcs.value
  return 'git'
})
const availableVcs = computed<ResolvedVcsProvider[]>(() => status.value?.available_vcs ?? [])

provide(SelectionSideChatOpenKey, request => {
  sideChatRequest.value = { ...request, nonce: ++sideChatNonce }
})

const history = useGitHistory({
  nodeId: () => props.nodeId,
  graphId: () => props.graphId,
  vcs: () => activeVcs.value,
})
const inspectingCommit = computed(() => Boolean(history.selectedCommitHash.value))

let diffRequestVersion = 0

const isWorking = computed(() => status.value?.node_working === true)
const isRemote = computed(() => status.value?.remote_enabled === true)
const dialogTitle = computed(() => {
  if (activeVcs.value === 'svn') return t('git.dialogTitleSvn')
  if (activeVcs.value === 'perforce') return t('git.dialogTitlePerforce')
  return t('git.dialogTitle')
})
const branchLabel = computed(() => {
  if (!status.value?.is_repo) return ''
  if (activeVcs.value === 'svn') {
    const rev = status.value.remote_name
    return rev ? `${status.value.branch || 'SVN'} · ${rev}` : (status.value.branch || 'SVN')
  }
  if (activeVcs.value === 'perforce') {
    return status.value.branch || status.value.remote_name || 'Perforce'
  }
  return status.value.branch || '(HEAD)'
})
const emptyRepoTitle = computed(() => {
  const reason = status.value?.unavailable_reason || ''
  if (activeVcs.value === 'svn') {
    return reason === 'svn_not_installed' ? t('git.svnNotInstalled') : t('git.notAnSvnRepo')
  }
  if (activeVcs.value === 'perforce') {
    if (reason === 'p4_not_installed') return t('git.p4NotInstalled')
    if (reason && reason !== 'not_p4_workspace' && reason !== 'outside_p4_client_root') {
      return t('git.p4ConnectionError', { detail: reason })
    }
    return t('git.notAPerforceRepo')
  }
  return t('git.notAGitRepo')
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

async function loadStatus(options?: { keepFeedback?: boolean; vcs?: VcsProvider }) {
  loadingStatus.value = true
  errorMessage.value = ''
  if (!options?.keepFeedback) {
    feedbackMessage.value = ''
    feedbackOutput.value = ''
  }
  const targetVcs = options?.vcs ?? requestedVcs.value
  try {
    const next = await getNodeGitStatus(props.nodeId, props.graphId, targetVcs)
    status.value = next
    if (next.is_repo) {
      const nextSelection = pickFallbackSelection(next)
      selectedFile.value = nextSelection
      if (nextSelection) await loadDiff(nextSelection, next.vcs ?? activeVcs.value)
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

async function loadDiff(file: GitFileSelection, vcsOverride?: ResolvedVcsProvider) {
  const version = ++diffRequestVersion
  loadingDiff.value = true
  diffError.value = ''
  try {
    const res = await getNodeGitDiff(
      props.nodeId,
      props.graphId,
      file.path,
      file.scope,
      vcsOverride ?? activeVcs.value,
    )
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

async function selectFileImmediate(file: GitFileSelection, options?: { openEdit?: boolean }) {
  history.clearSelectedCommit()
  selectedFile.value = file
  mobilePane.value = 'diff'
  await loadDiff(file)
  if (
    options?.openEdit
    && selectedFile.value?.path === file.path
    && selectedFile.value?.scope === file.scope
    && diffData.value?.editable
  ) {
    await nextTick()
    void diffEditorRef.value?.openFullEditMode()
  }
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
  void selectFileImmediate(file)
}

function handleEditFile(file: GitFileSelection) {
  if (!inspectingCommit.value && selectedFile.value?.path === file.path && selectedFile.value?.scope === file.scope) {
    mobilePane.value = 'diff'
    if (diffData.value?.editable) void diffEditorRef.value?.openFullEditMode()
    return
  }
  if (!inspectingCommit.value && diffEditorRef.value?.hasUnsavedChanges()) {
    pendingConfirm.value = { kind: 'switch-unsaved', file, openEdit: true }
    return
  }
  void selectFileImmediate(file, { openEdit: true })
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

function switchVcsImmediate(nextVcs: ResolvedVcsProvider) {
  requestedVcs.value = nextVcs
  saveSelectedVcs(props.graphId, props.nodeId, nextVcs)
  selectedFile.value = null
  diffData.value = null
  diffError.value = ''
  history.resetHistory()
  void loadStatus({ vcs: nextVcs })
}

function handleSwitchVcs(nextVcs: ResolvedVcsProvider) {
  if (actionBusy.value || loadingStatus.value) return
  if (activeVcs.value === nextVcs && requestedVcs.value === nextVcs) return
  if (!inspectingCommit.value && diffEditorRef.value?.hasUnsavedChanges()) {
    pendingConfirm.value = { kind: 'switch-vcs-unsaved', vcs: nextVcs }
    return
  }
  switchVcsImmediate(nextVcs)
}

function vcsOptionLabel(vcs: ResolvedVcsProvider): string {
  if (vcs === 'svn') return t('git.vcsSvn')
  if (vcs === 'perforce') return t('git.vcsPerforce')
  return t('git.vcsGit')
}

async function applyAction(
  action: 'stage' | 'unstage' | 'discard' | 'ignore' | 'untrack' | 'commit' | 'fetch' | 'pull' | 'push',
  payload: Record<string, unknown> = {},
) {
  if (actionBusy.value) return
  actionBusy.value = true
  activeAction.value = action
  errorMessage.value = ''
  feedbackMessage.value = ''
  feedbackOutput.value = ''
  try {
    const res = await runNodeGitAction(props.nodeId, props.graphId, {
      action,
      vcs: activeVcs.value,
      ...payload,
    })
    feedbackMessage.value = res.summary || t('git.actionSucceeded')
    feedbackOutput.value = [res.stdout, res.stderr].filter((s) => s && s.trim()).join('\n').trim()
    if (action === 'commit') commitMessage.value = ''
    if (res.status) {
      status.value = res.status
      const nextSelection = pickFallbackSelection(res.status)
      selectedFile.value = nextSelection
      if (nextSelection) await loadDiff(nextSelection, res.status.vcs ?? activeVcs.value)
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

function requestUntrack(file: GitFileSelection) {
  pendingConfirm.value = { kind: 'untrack', file }
}

function handleIgnore(request: GitIgnoreRequest) {
  void applyAction('ignore', { path: request.path, ignore_target: request.target })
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

function openP4ConfigDialog() {
  if (actionBusy.value) return
  p4ConfigError.value = ''
  p4ConfigDialogOpen.value = true
}

function closeP4ConfigDialog() {
  if (actionBusy.value) return
  p4ConfigDialogOpen.value = false
  p4ConfigError.value = ''
}

async function saveP4Config(config: PerforceConnectionConfig) {
  if (actionBusy.value) return
  actionBusy.value = true
  activeAction.value = 'set_p4_config'
  p4ConfigError.value = ''
  errorMessage.value = ''
  feedbackMessage.value = ''
  feedbackOutput.value = ''
  try {
    const res = await runNodeGitAction(props.nodeId, props.graphId, {
      action: 'set_p4_config',
      vcs: 'perforce',
      p4_config: config,
    })
    p4ConfigDialogOpen.value = false
    feedbackMessage.value = res.summary || t('git.p4ConfigSaved')
    if (res.status) {
      status.value = res.status
      requestedVcs.value = 'perforce'
      saveSelectedVcs(props.graphId, props.nodeId, 'perforce')
      if (res.status.is_repo) {
        const nextSelection = pickFallbackSelection(res.status)
        selectedFile.value = nextSelection
        if (nextSelection) await loadDiff(nextSelection, 'perforce')
        void history.loadHistory()
      } else {
        selectedFile.value = null
        diffData.value = null
        history.resetHistory()
      }
    } else {
      await loadStatus({ keepFeedback: true, vcs: 'perforce' })
    }
  } catch (error) {
    p4ConfigError.value = appErrorMessage(error, t('git.actionFailed'))
  } finally {
    actionBusy.value = false
    activeAction.value = ''
  }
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
  } else if (pending.kind === 'untrack') {
    await applyAction('untrack', { path: pending.file.path })
  } else if (pending.kind === 'pull') {
    await applyAction('pull')
  } else if (pending.kind === 'close-unsaved') {
    emit('close')
  } else if (pending.kind === 'switch-unsaved') {
    void selectFileImmediate(pending.file, { openEdit: pending.openEdit })
  } else if (pending.kind === 'switch-commit-unsaved') {
    selectCommitImmediate(pending.commit)
  } else if (pending.kind === 'switch-vcs-unsaved') {
    switchVcsImmediate(pending.vcs)
  }
}

function onFileSaved() {
  feedbackMessage.value = t('git.fileSaved')
  feedbackOutput.value = ''
  void loadStatus({ keepFeedback: true })
}

function onPathCopied(kind: GitCopyKind = 'relative') {
  if (kind === 'full') feedbackMessage.value = t('git.fullPathCopied')
  else if (kind === 'name') feedbackMessage.value = t('git.fileNameCopied')
  else feedbackMessage.value = t('git.pathCopied')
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
    if (p4ConfigDialogOpen.value) {
      event.preventDefault()
      closeP4ConfigDialog()
      return
    }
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
      p4ConfigDialogOpen.value
      || remoteUrlDialogOpen.value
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
  p4ConfigDialogOpen.value = false
  p4ConfigError.value = ''
  sideChatRequest.value = null
  requestedVcs.value = readSavedVcs(props.graphId, props.nodeId)
  history.resetHistory()
  void loadStatus()
})

onMounted(() => {
  window.addEventListener('keydown', onKeydown)
  void loadStatus()
})

onBeforeUnmount(() => {
  stopSidebarResize?.()
  stopSidebarResize = null
  window.removeEventListener('keydown', onKeydown)
})
</script>

<template>
  <Teleport to="body">
    <div class="git-dialog-backdrop" @mousedown.self="requestClose">
      <section :class="['git-dialog', sideChatRequest && 'has-side-chat']" role="dialog" aria-modal="true" :aria-label="dialogTitle">
        <header class="git-dialog-header">
          <div class="git-dialog-identity">
            <div class="git-dialog-title-row">
              <h2>{{ dialogTitle }}</h2>
              <div class="git-vcs-switch" role="group" :aria-label="t('git.vcsSwitcherLabel')">
                <button
                  v-for="option in VCS_OPTIONS"
                  :key="option"
                  type="button"
                  :data-vcs-option="option"
                  :aria-pressed="activeVcs === option"
                  :class="['git-vcs-btn', activeVcs === option && 'is-active']"
                  :title="availableVcs.includes(option) ? `${vcsOptionLabel(option)} (${t('git.vcsDetectedTooltip')})` : vcsOptionLabel(option)"
                  :disabled="actionBusy || loadingStatus"
                  @click="handleSwitchVcs(option)"
                >
                  <span v-if="availableVcs.includes(option)" class="git-vcs-dot" aria-hidden="true" />
                  <span>{{ vcsOptionLabel(option) }}</span>
                </button>
              </div>
              <span class="git-node-pill">{{ nodeName }}</span>
              <span v-if="isRemote" class="git-remote-pill">{{ t('git.remoteBadge') }}</span>
              <span v-if="branchLabel" class="git-branch-pill">
                <span>{{ branchLabel }}</span>
                <span v-if="activeVcs === 'git' && status && status.ahead > 0" class="git-ab-ahead">↑{{ status.ahead }}</span>
                <span v-if="activeVcs === 'git' && status && status.behind > 0" class="git-ab-behind">↓{{ status.behind }}</span>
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
            <template v-if="activeVcs === 'git' && status?.is_repo">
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
            <template v-else-if="activeVcs === 'svn' && status?.is_repo">
              <ActionButton variant="primary" compact :disabled="actionBusy" @click="requestPull">
                {{ activeAction === 'pull' ? t('git.svnUpdating') : t('git.svnUpdate') }}
              </ActionButton>
            </template>
            <template v-else-if="activeVcs === 'perforce'">
              <ActionButton compact :disabled="actionBusy" @click="openP4ConfigDialog">
                {{ t('git.p4Config') }}
              </ActionButton>
              <ActionButton v-if="status?.is_repo" variant="primary" compact :disabled="actionBusy" @click="requestPull">
                {{ activeAction === 'pull' ? t('git.p4Syncing') : t('git.p4Sync') }}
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
          <strong>{{ emptyRepoTitle }}</strong>
          <p>{{ status.workspace_path }}</p>
          <ActionButton v-if="activeVcs === 'perforce'" compact @click="openP4ConfigDialog">
            {{ t('git.p4Config') }}
          </ActionButton>
        </div>

        <div
          v-else-if="status?.is_repo"
          ref="workspaceBodyRef"
          :class="['git-workspace-body', `mobile-pane-${mobilePane}`]"
          :style="sidebarStyle"
        >
          <GitFileListPane
            ref="fileListRef"
            :vcs="activeVcs"
            :repo-root="status.repo_root || status.workspace_path"
            :entries="status.entries"
            :selected="inspectingCommit ? null : selectedFile"
            :busy="actionBusy"
            :commit-message="commitMessage"
            :committing="activeAction === 'commit'"
            :history-expanded="historyExpanded"
            @update:commit-message="commitMessage = $event"
            @select="handleSelectFile"
            @edit="handleEditFile"
            @stage="applyAction('stage', { paths: $event })"
            @stage-all="applyAction('stage', { all: true })"
            @unstage="applyAction('unstage', { paths: $event })"
            @unstage-all="applyAction('unstage', { all: true })"
            @ignore="handleIgnore"
            @untrack="requestUntrack"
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
          <div
            :class="['git-pane-resizer', 'git-pane-resizer-col', resizingSidebar && 'is-active']"
            role="separator"
            aria-orientation="vertical"
            :aria-label="t('git.resizeSidebar')"
            :title="t('git.resizeSidebar')"
            @pointerdown="startSidebarResize"
            @dblclick="resetSidebarWidth"
          />
          <GitCommitDetailPane
            v-if="inspectingCommit"
            :node-id="nodeId"
            :graph-id="graphId"
            :vcs="activeVcs"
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
            :vcs="activeVcs"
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

        <GitP4ConfigOverlay
          v-if="p4ConfigDialogOpen"
          :initial-config="status?.p4_config"
          :saving="activeAction === 'set_p4_config'"
          :error="p4ConfigError"
          @cancel="closeP4ConfigDialog"
          @save="saveP4Config"
        />
      </section>
    </div>
  </Teleport>
</template>

<style src="./nodeGitDialog.css"></style>
<style src="./gitHistory.css"></style>
