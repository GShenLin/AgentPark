<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { GitStatusEntry, ResolvedVcsProvider } from '../../api/git'
import { copyText } from '../../clipboard'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import DangerButton from '../DangerButton.vue'
import {
  collectFolderActionPaths,
  formatFolderHint,
  getFileIgnoreCandidates,
  joinRepoPath,
  type GitCopyKind,
  type GitIgnoreRequest,
} from './gitFileActions'
import type { GitFileSelection } from './types'

export type GitContextMenuFileItem = GitFileSelection & {
  key: string
  fileName: string
  dirPath: string
}

const props = defineProps<{
  x: number
  y: number
  item: GitContextMenuFileItem
  vcs: ResolvedVcsProvider
  busy: boolean
  repoRoot: string
  entries: GitStatusEntry[]
}>()

const emit = defineEmits<{
  (event: 'close'): void
  (event: 'stage', paths: string[]): void
  (event: 'unstage', paths: string[]): void
  (event: 'edit', file: GitFileSelection): void
  (event: 'ignore', request: GitIgnoreRequest): void
  (event: 'untrack', file: GitFileSelection): void
  (event: 'discard', file: GitFileSelection): void
  (event: 'copied', kind: GitCopyKind): void
}>()

const menuRef = ref<HTMLElement | null>(null)
const pos = ref({ x: props.x, y: props.y })

const isGit = computed(() => props.vcs === 'git')
const candidates = computed(() => getFileIgnoreCandidates(props.item.path))
const fullPath = computed(() => joinRepoPath(props.repoRoot, props.item.path))
const canEdit = computed(() => props.item.statusCode !== 'D')
const canUntrack = computed(() => props.item.scope !== 'untracked' && props.item.statusCode !== 'D')
const hasPrimarySection = computed(
  () =>
    props.item.scope !== 'staged'
    || isGit.value
    || folderStagePaths.value.length > 1
    || folderUnstagePaths.value.length > 1
    || canEdit.value,
)

const folderStagePaths = computed(() => {
  if (!props.item.dirPath || props.item.scope === 'staged') return []
  return collectFolderActionPaths(props.entries, props.item.dirPath, 'stage', props.vcs)
})
const folderUnstagePaths = computed(() => {
  if (!props.item.dirPath || props.item.scope !== 'staged' || !isGit.value) return []
  return collectFolderActionPaths(props.entries, props.item.dirPath, 'unstage', props.vcs)
})

const ignoreTargetLabel = computed(() => {
  if (props.vcs === 'svn') return 'svn:ignore'
  if (props.vcs === 'perforce') return '.p4ignore'
  return '.gitignore'
})

function toSelection(): GitFileSelection {
  return {
    path: props.item.path,
    scope: props.item.scope,
    statusCode: props.item.statusCode,
    originalPath: props.item.originalPath,
    conflicted: props.item.conflicted,
  }
}

function clampPosition() {
  const pad = 12
  const el = menuRef.value
  const width = el?.offsetWidth || 236
  const height = el?.offsetHeight || 340
  const maxX = Math.max(pad, window.innerWidth - width - pad)
  const maxY = Math.max(pad, window.innerHeight - height - pad)
  pos.value = {
    x: Math.min(Math.max(pad, props.x), maxX),
    y: Math.min(Math.max(pad, props.y), maxY),
  }
}

watch(
  () => [props.x, props.y, props.item.key],
  () => {
    clampPosition()
    void nextTick(clampPosition)
  },
  { immediate: true },
)

onMounted(() => {
  void nextTick(clampPosition)
  window.addEventListener('resize', clampPosition)
})

onBeforeUnmount(() => {
  window.removeEventListener('resize', clampPosition)
})

async function copyValue(value: string, kind: GitCopyKind) {
  emit('close')
  if (!value) return
  try {
    await copyText(value)
    emit('copied', kind)
  } catch {
    // Clipboard errors are non-fatal.
  }
}

function triggerStage(paths: string[]) {
  emit('close')
  emit('stage', paths)
}

function triggerUnstage(paths: string[]) {
  emit('close')
  emit('unstage', paths)
}

function triggerEdit() {
  emit('close')
  emit('edit', toSelection())
}

function triggerIgnore(request: GitIgnoreRequest) {
  emit('close')
  emit('ignore', request)
}

function triggerUntrack() {
  emit('close')
  emit('untrack', toSelection())
}

function triggerDiscard() {
  emit('close')
  emit('discard', toSelection())
}
</script>

<template>
  <Teleport to="body">
    <div
      ref="menuRef"
      class="git-file-context-menu"
      role="menu"
      :style="{ left: `${pos.x}px`, top: `${pos.y}px` }"
      @pointerdown.stop
      @contextmenu.prevent
    >
      <ActionButton
        v-if="item.scope !== 'staged'"
        variant="menu"
        :disabled="busy"
        @click="triggerStage([item.path])"
      >
        {{ isGit ? t('git.stage') : t('git.addToVcs') }}
      </ActionButton>
      <ActionButton
        v-else-if="isGit"
        variant="menu"
        :disabled="busy"
        @click="triggerUnstage([item.path])"
      >
        {{ t('git.unstage') }}
      </ActionButton>

      <ActionButton
        v-if="folderStagePaths.length > 1"
        variant="menu"
        :disabled="busy"
        :title="item.dirPath"
        @click="triggerStage(folderStagePaths)"
      >
        <span class="git-menu-item-row">
          <span>{{ isGit ? t('git.stageFolder') : t('git.addFolderToVcs') }}</span>
          <span class="git-menu-hint">({{ folderStagePaths.length }})</span>
        </span>
      </ActionButton>
      <ActionButton
        v-if="folderUnstagePaths.length > 1"
        variant="menu"
        :disabled="busy"
        :title="item.dirPath"
        @click="triggerUnstage(folderUnstagePaths)"
      >
        <span class="git-menu-item-row">
          <span>{{ t('git.unstageFolder') }}</span>
          <span class="git-menu-hint">({{ folderUnstagePaths.length }})</span>
        </span>
      </ActionButton>

      <ActionButton
        v-if="canEdit"
        variant="menu"
        :disabled="busy"
        @click="triggerEdit"
      >
        {{ t('git.openInEditor') }}
      </ActionButton>

      <div v-if="hasPrimarySection" class="git-menu-divider" role="separator" />

      <ActionButton
        variant="menu"
        :disabled="busy"
        :title="t('git.ignoreRuleTooltip', { target: ignoreTargetLabel, pattern: candidates.filePath })"
        @click="triggerIgnore({ path: candidates.filePath, target: 'file' })"
      >
        {{ t('git.ignoreFile') }}
      </ActionButton>

      <ActionButton
        v-if="candidates.parentDir"
        variant="menu"
        :disabled="busy"
        :title="t('git.ignoreRuleTooltip', { target: ignoreTargetLabel, pattern: `${candidates.parentDir}/` })"
        @click="triggerIgnore({ path: candidates.parentDir, target: 'folder' })"
      >
        <span class="git-menu-item-row">
          <span>{{ candidates.topDir ? t('git.ignoreCurrentFolder') : t('git.ignoreFolder') }}</span>
          <span class="git-menu-hint">{{ formatFolderHint(candidates.parentDir) }}</span>
        </span>
      </ActionButton>

      <ActionButton
        v-if="candidates.topDir"
        variant="menu"
        :disabled="busy"
        :title="t('git.ignoreRuleTooltip', { target: ignoreTargetLabel, pattern: `${candidates.topDir}/` })"
        @click="triggerIgnore({ path: candidates.topDir, target: 'folder' })"
      >
        <span class="git-menu-item-row">
          <span>{{ t('git.ignoreTopFolder') }}</span>
          <span class="git-menu-hint">{{ formatFolderHint(candidates.topDir) }}</span>
        </span>
      </ActionButton>

      <ActionButton
        v-if="candidates.extension"
        variant="menu"
        :disabled="busy"
        :title="t('git.ignoreRuleTooltip', { target: ignoreTargetLabel, pattern: `*${candidates.extension}` })"
        @click="triggerIgnore({ path: candidates.filePath, target: 'extension' })"
      >
        <span class="git-menu-item-row">
          <span>{{ t('git.ignoreExtension') }}</span>
          <span class="git-menu-hint">*{{ candidates.extension }}</span>
        </span>
      </ActionButton>

      <div class="git-menu-divider" role="separator" />

      <ActionButton variant="menu" @click="copyValue(item.path, 'relative')">
        {{ t('git.copyPath') }}
      </ActionButton>
      <ActionButton v-if="fullPath" variant="menu" @click="copyValue(fullPath, 'full')">
        {{ t('git.copyFullPath') }}
      </ActionButton>
      <ActionButton variant="menu" @click="copyValue(item.fileName, 'name')">
        {{ t('git.copyFileName') }}
      </ActionButton>

      <div class="git-menu-divider" role="separator" />

      <DangerButton
        v-if="canUntrack"
        variant="menu"
        :disabled="busy"
        @click="triggerUntrack"
      >
        {{ t('git.stopTrackingKeepLocal') }}
      </DangerButton>
      <DangerButton
        variant="menu"
        :disabled="busy"
        @click="triggerDiscard"
      >
        {{ item.scope === 'untracked' ? t('git.deleteUntracked') : t('git.discardChanges') }}
      </DangerButton>
    </div>
  </Teleport>
</template>
