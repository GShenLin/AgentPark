<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import type { GitDiffScope, GitStatusEntry, ResolvedVcsProvider } from '../../api/git'
import { copyText } from '../../clipboard'
import { useTouchLongPress } from '../../composables/useTouchLongPress'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import DangerButton from '../DangerButton.vue'
import {
  clampNumber,
  DEFAULT_CHANGES_RATIO,
  MAX_CHANGES_RATIO,
  MIN_CHANGES_RATIO,
  readGitChangesRatio,
  saveGitChangesRatio,
  startPointerResize,
} from './gitLayoutResize'
import { stepFileListIndex } from './inlineDiffEdits'
import type { GitFileSelection } from './types'

const props = defineProps<{
  vcs?: ResolvedVcsProvider
  entries: GitStatusEntry[]
  selected: GitFileSelection | null
  busy: boolean
  commitMessage: string
  committing: boolean
  historyExpanded?: boolean
}>()

const emit = defineEmits<{
  (event: 'update:commitMessage', value: string): void
  (event: 'select', file: GitFileSelection): void
  (event: 'stage', paths: string[]): void
  (event: 'stage-all'): void
  (event: 'unstage', paths: string[]): void
  (event: 'unstage-all'): void
  (event: 'discard', file: GitFileSelection): void
  (event: 'commit'): void
  (event: 'copied'): void
}>()

type FileRowItem = GitFileSelection & {
  key: string
  fileName: string
  dirPath: string
}

function splitPath(relPath: string) {
  const idx = relPath.lastIndexOf('/')
  if (idx < 0) return { fileName: relPath, dirPath: '' }
  return { fileName: relPath.slice(idx + 1), dirPath: relPath.slice(0, idx) }
}

function toRow(entry: GitStatusEntry, scope: GitDiffScope, statusCode: string): FileRowItem {
  const { fileName, dirPath } = splitPath(entry.path)
  return {
    key: `${scope}:${entry.path}`,
    path: entry.path,
    scope,
    statusCode,
    originalPath: entry.original_path,
    conflicted: entry.conflicted,
    fileName,
    dirPath,
  }
}

const conflictedRows = computed(() =>
  props.entries.filter((e) => e.conflicted).map((e) => toRow(e, 'unstaged', 'U')),
)
const stagedRows = computed(() =>
  props.entries.filter((e) => e.staged && !e.conflicted).map((e) => toRow(e, 'staged', e.index_status || 'M')),
)
const unstagedRows = computed(() =>
  props.entries.filter((e) => e.unstaged && !e.conflicted).map((e) => toRow(e, 'unstaged', e.worktree_status || 'M')),
)
const untrackedRows = computed(() =>
  props.entries.filter((e) => e.untracked).map((e) => toRow(e, 'untracked', '?')),
)

const totalChanges = computed(
  () => conflictedRows.value.length + stagedRows.value.length + unstagedRows.value.length + untrackedRows.value.length,
)
const orderedRows = computed<FileRowItem[]>(() => [
  ...conflictedRows.value,
  ...stagedRows.value,
  ...unstagedRows.value,
  ...untrackedRows.value,
])
const fileGroupsRef = ref<HTMLElement | null>(null)
const sectionsRef = ref<HTMLElement | null>(null)
const changesExpanded = ref(true)
const changesRatio = ref(readGitChangesRatio())
const resizingSplit = ref(false)
let stopSplitResize: (() => void) | null = null

const showChangesHistoryResizer = computed(
  () => changesExpanded.value && totalChanges.value > 0 && props.historyExpanded !== false,
)
const changesSectionStyle = computed(() => {
  if (!showChangesHistoryResizer.value) return undefined
  const pct = (changesRatio.value * 100).toFixed(2)
  return { flex: `0 0 ${pct}%` }
})

function startChangesHistoryResize(event: PointerEvent) {
  stopSplitResize?.()
  const totalHeight = sectionsRef.value?.clientHeight || 0
  if (totalHeight <= 0) return
  const startRatio = changesRatio.value
  resizingSplit.value = true
  stopSplitResize = startPointerResize({
    event,
    axis: 'y',
    onMove(delta) {
      changesRatio.value = clampNumber(startRatio + delta / totalHeight, MIN_CHANGES_RATIO, MAX_CHANGES_RATIO)
    },
    onEnd() {
      resizingSplit.value = false
      stopSplitResize = null
      saveGitChangesRatio(changesRatio.value)
    },
  })
}

function resetChangesHistoryRatio() {
  changesRatio.value = DEFAULT_CHANGES_RATIO
  saveGitChangesRatio(changesRatio.value)
}
const isGit = computed(() => (props.vcs ?? 'git') === 'git')
const isPerforce = computed(() => props.vcs === 'perforce')
const hasUnstagedOrUntracked = computed(() => unstagedRows.value.length + untrackedRows.value.length > 0)
const showStageAllButton = computed(() =>
  isGit.value ? hasUnstagedOrUntracked.value : (isPerforce.value || untrackedRows.value.length > 0),
)
const stageAllLabel = computed(() => {
  if (isGit.value) return t('git.stageAllShort')
  if (isPerforce.value) return t('git.reconcileAll')
  return t('git.addAllToVcs')
})
const commitButtonLabel = computed(() => {
  if (props.committing) return isPerforce.value ? t('git.submitting') : t('git.committing')
  return isPerforce.value
    ? t('git.submitWithCount', { count: stagedRows.value.length })
    : t('git.commitWithCount', { count: stagedRows.value.length })
})
const canCommit = computed(
  () => !props.busy && !props.committing && stagedRows.value.length > 0 && props.commitMessage.trim().length > 0,
)

const contextMenu = ref<{ x: number; y: number; item: FileRowItem } | null>(null)

function openContextMenuAt(x: number, y: number, item: FileRowItem) {
  const maxX = Math.max(12, window.innerWidth - 210)
  const maxY = Math.max(12, window.innerHeight - 190)
  contextMenu.value = {
    x: Math.min(Math.max(12, x), maxX),
    y: Math.min(Math.max(12, y), maxY),
    item,
  }
}

function onRowContextMenu(event: MouseEvent, item: FileRowItem) {
  event.preventDefault()
  openContextMenuAt(event.clientX, event.clientY, item)
}

function onRowMoreClick(event: MouseEvent, item: FileRowItem) {
  event.stopPropagation()
  const target = event.currentTarget as HTMLElement | null
  const rect = target?.getBoundingClientRect()
  if (rect) openContextMenuAt(rect.left - 140, rect.bottom + 4, item)
  else openContextMenuAt(event.clientX, event.clientY, item)
}

const touchLongPress = useTouchLongPress<FileRowItem>({
  onLongPress(item, event) {
    const touch = event.touches[0]
    openContextMenuAt(touch?.clientX ?? 24, touch?.clientY ?? 120, item)
  },
})

function onRowClick(item: FileRowItem) {
  if (touchLongPress.consumeSuppressedClick()) return
  emit('select', {
    path: item.path,
    scope: item.scope,
    statusCode: item.statusCode,
    originalPath: item.originalPath,
    conflicted: item.conflicted,
  })
}

function stepSelection(delta: -1 | 1): boolean {
  const rows = orderedRows.value
  if (!rows.length) return false
  const currentIndex = props.selected
    ? rows.findIndex((item) => item.path === props.selected!.path && item.scope === props.selected!.scope)
    : -1
  const nextIndex = stepFileListIndex(currentIndex, rows.length, delta)
  const nextItem = rows[nextIndex]
  if (!nextItem) return false
  if (nextIndex !== currentIndex) {
    emit('select', {
      path: nextItem.path,
      scope: nextItem.scope,
      statusCode: nextItem.statusCode,
      originalPath: nextItem.originalPath,
      conflicted: nextItem.conflicted,
    })
  }
  void nextTick(() => {
    const container = fileGroupsRef.value
    if (!container) return
    const target = Array.from(container.querySelectorAll<HTMLElement>('[data-git-row-key]'))
      .find((el) => el.dataset.gitRowKey === nextItem.key)
    target?.scrollIntoView({ block: 'nearest' })
  })
  return true
}

function onFileListKeydown(event: KeyboardEvent) {
  if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    event.stopPropagation()
    stepSelection(1)
  } else if (event.key === 'ArrowUp') {
    event.preventDefault()
    event.stopPropagation()
    stepSelection(-1)
  }
}

defineExpose({
  stepSelection,
  hasContextMenu: () => contextMenu.value !== null,
})

function closeContextMenu() {
  contextMenu.value = null
}

function isSelected(item: FileRowItem) {
  return props.selected?.path === item.path && props.selected?.scope === item.scope
}

function statusClass(code: string) {
  if (code === 'A' || code === '?') return 'status-added'
  if (code === 'D') return 'status-deleted'
  if (code === 'U') return 'status-conflict'
  if (code === 'R' || code === 'C') return 'status-renamed'
  return 'status-modified'
}

async function copyRelPath(item: FileRowItem) {
  closeContextMenu()
  try {
    await copyText(item.path)
    emit('copied')
  } catch {
    // Clipboard errors are non-fatal.
  }
}

function triggerMenuStage(item: FileRowItem) {
  closeContextMenu()
  emit('stage', [item.path])
}

function triggerMenuUnstage(item: FileRowItem) {
  closeContextMenu()
  emit('unstage', [item.path])
}

function triggerMenuDiscard(item: FileRowItem) {
  closeContextMenu()
  emit('discard', {
    path: item.path,
    scope: item.scope,
    statusCode: item.statusCode,
    originalPath: item.originalPath,
    conflicted: item.conflicted,
  })
}

function onCommitKeydown(event: KeyboardEvent) {
  if ((event.ctrlKey || event.metaKey) && event.key === 'Enter' && canCommit.value) {
    event.preventDefault()
    emit('commit')
  }
}

function onWindowKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && contextMenu.value) {
    event.stopPropagation()
    closeContextMenu()
  }
}

onMounted(() => {
  window.addEventListener('pointerdown', closeContextMenu)
  window.addEventListener('keydown', onWindowKeydown, true)
})

onBeforeUnmount(() => {
  stopSplitResize?.()
  stopSplitResize = null
  window.removeEventListener('pointerdown', closeContextMenu)
  window.removeEventListener('keydown', onWindowKeydown, true)
})
</script>

<template>
  <aside class="git-sidebar">
    <section class="git-commit-box">
      <textarea
        class="git-commit-input"
        :value="commitMessage"
        :placeholder="isPerforce ? t('git.submitPlaceholder') : t('git.commitPlaceholder')"
        :disabled="busy || committing"
        rows="3"
        @input="emit('update:commitMessage', ($event.target as HTMLTextAreaElement).value)"
        @keydown="onCommitKeydown"
      />
      <div class="git-commit-actions">
        <ActionButton
          variant="primary"
          compact
          class="git-commit-btn"
          :disabled="!canCommit"
          @click="emit('commit')"
        >
          {{ commitButtonLabel }}
        </ActionButton>
        <ActionButton
          v-if="showStageAllButton"
          compact
          :disabled="busy"
          :title="isGit ? t('git.stageAll') : stageAllLabel"
          @click="emit('stage-all')"
        >
          {{ stageAllLabel }}
        </ActionButton>
        <ActionButton
          v-if="isGit && stagedRows.length > 0"
          compact
          :disabled="busy"
          :title="t('git.unstageAll')"
          @click="emit('unstage-all')"
        >
          {{ t('git.unstageAllShort') }}
        </ActionButton>
      </div>
    </section>

    <div ref="sectionsRef" class="git-sidebar-sections">
      <section
        :class="[
          'git-changes-section',
          !changesExpanded && 'is-collapsed',
          totalChanges === 0 && 'is-empty',
        ]"
        :style="changesSectionStyle"
      >
        <button
          type="button"
          class="git-section-toggle"
          :aria-expanded="changesExpanded"
          @click="changesExpanded = !changesExpanded"
        >
          <span class="git-section-chevron">{{ changesExpanded ? '▾' : '▸' }}</span>
          <span class="git-section-title">{{ t('git.changesSectionTitle') }}</span>
          <span class="git-group-count">{{ totalChanges }}</span>
        </button>

        <div v-if="changesExpanded" ref="fileGroupsRef" class="git-file-groups" @keydown="onFileListKeydown">
      <div v-if="totalChanges === 0" class="git-empty-list">
        {{ t('git.cleanWorkingTree') }}
      </div>

      <section v-if="conflictedRows.length" class="git-group">
        <header class="git-group-head">
          <span>{{ t('git.groupConflicted') }}</span>
          <span class="git-group-count">{{ conflictedRows.length }}</span>
        </header>
        <div
          v-for="item in conflictedRows"
          :key="item.key"
          :data-git-row-key="item.key"
          :class="['git-file-row', isSelected(item) && 'is-selected']"
          role="button"
          tabindex="0"
          @click="onRowClick(item)"
          @keydown.enter="onRowClick(item)"
          @contextmenu="onRowContextMenu($event, item)"
          @touchstart.passive="touchLongPress.onTouchStart($event, item)"
          @touchmove.passive="touchLongPress.onTouchMove($event)"
          @touchend="touchLongPress.onTouchEnd"
          @touchcancel="touchLongPress.onTouchCancel"
        >
          <span :class="['git-status-badge', statusClass(item.statusCode)]">{{ item.statusCode }}</span>
          <span class="git-file-meta">
            <span class="git-file-name">{{ item.fileName }}</span>
            <span v-if="item.dirPath" class="git-file-dir">{{ item.dirPath }}</span>
          </span>
          <span class="git-row-actions">
            <button type="button" class="git-row-icon" :disabled="busy" :title="t('git.stage')" @click.stop="emit('stage', [item.path])">+</button>
            <button type="button" class="git-row-icon git-row-more" :aria-label="t('mobile.moreActions')" @click="onRowMoreClick($event, item)">···</button>
          </span>
        </div>
      </section>

      <section v-if="stagedRows.length" class="git-group">
        <header class="git-group-head">
          <span>{{ isGit ? t('git.groupStaged') : t('git.groupPendingChanges') }}</span>
          <span class="git-group-count">{{ stagedRows.length }}</span>
        </header>
        <div
          v-for="item in stagedRows"
          :key="item.key"
          :data-git-row-key="item.key"
          :class="['git-file-row', isSelected(item) && 'is-selected']"
          role="button"
          tabindex="0"
          @click="onRowClick(item)"
          @keydown.enter="onRowClick(item)"
          @contextmenu="onRowContextMenu($event, item)"
          @touchstart.passive="touchLongPress.onTouchStart($event, item)"
          @touchmove.passive="touchLongPress.onTouchMove($event)"
          @touchend="touchLongPress.onTouchEnd"
          @touchcancel="touchLongPress.onTouchCancel"
        >
          <span :class="['git-status-badge', statusClass(item.statusCode)]">{{ item.statusCode }}</span>
          <span class="git-file-meta">
            <span class="git-file-name">{{ item.fileName }}</span>
            <span v-if="item.dirPath" class="git-file-dir">{{ item.dirPath }}</span>
          </span>
          <span class="git-row-actions">
            <button
              v-if="isGit"
              type="button"
              class="git-row-icon"
              :disabled="busy"
              :title="t('git.unstage')"
              @click.stop="emit('unstage', [item.path])"
            >−</button>
            <button
              v-else
              type="button"
              class="git-row-icon"
              :disabled="busy"
              :title="t('git.discardChanges')"
              @click.stop="emit('discard', { path: item.path, scope: item.scope, statusCode: item.statusCode, originalPath: item.originalPath, conflicted: item.conflicted })"
            >↩</button>
            <button type="button" class="git-row-icon git-row-more" :aria-label="t('mobile.moreActions')" @click="onRowMoreClick($event, item)">···</button>
          </span>
        </div>
      </section>

      <section v-if="unstagedRows.length" class="git-group">
        <header class="git-group-head">
          <span>{{ t('git.groupUnstaged') }}</span>
          <span class="git-group-count">{{ unstagedRows.length }}</span>
        </header>
        <div
          v-for="item in unstagedRows"
          :key="item.key"
          :data-git-row-key="item.key"
          :class="['git-file-row', isSelected(item) && 'is-selected']"
          role="button"
          tabindex="0"
          @click="onRowClick(item)"
          @keydown.enter="onRowClick(item)"
          @contextmenu="onRowContextMenu($event, item)"
          @touchstart.passive="touchLongPress.onTouchStart($event, item)"
          @touchmove.passive="touchLongPress.onTouchMove($event)"
          @touchend="touchLongPress.onTouchEnd"
          @touchcancel="touchLongPress.onTouchCancel"
        >
          <span :class="['git-status-badge', statusClass(item.statusCode)]">{{ item.statusCode }}</span>
          <span class="git-file-meta">
            <span class="git-file-name">{{ item.fileName }}</span>
            <span v-if="item.dirPath" class="git-file-dir">{{ item.dirPath }}</span>
          </span>
          <span class="git-row-actions">
            <button type="button" class="git-row-icon" :disabled="busy" :title="t('git.stage')" @click.stop="emit('stage', [item.path])">+</button>
            <button type="button" class="git-row-icon git-row-more" :aria-label="t('mobile.moreActions')" @click="onRowMoreClick($event, item)">···</button>
          </span>
        </div>
      </section>

      <section v-if="untrackedRows.length" class="git-group">
        <header class="git-group-head">
          <span>{{ t('git.groupUntracked') }}</span>
          <span class="git-group-count">{{ untrackedRows.length }}</span>
        </header>
        <div
          v-for="item in untrackedRows"
          :key="item.key"
          :data-git-row-key="item.key"
          :class="['git-file-row', isSelected(item) && 'is-selected']"
          role="button"
          tabindex="0"
          @click="onRowClick(item)"
          @keydown.enter="onRowClick(item)"
          @contextmenu="onRowContextMenu($event, item)"
          @touchstart.passive="touchLongPress.onTouchStart($event, item)"
          @touchmove.passive="touchLongPress.onTouchMove($event)"
          @touchend="touchLongPress.onTouchEnd"
          @touchcancel="touchLongPress.onTouchCancel"
        >
          <span :class="['git-status-badge', statusClass(item.statusCode)]">{{ item.statusCode }}</span>
          <span class="git-file-meta">
            <span class="git-file-name">{{ item.fileName }}</span>
            <span v-if="item.dirPath" class="git-file-dir">{{ item.dirPath }}</span>
          </span>
          <span class="git-row-actions">
            <button type="button" class="git-row-icon" :disabled="busy" :title="t('git.stage')" @click.stop="emit('stage', [item.path])">+</button>
            <button type="button" class="git-row-icon git-row-more" :aria-label="t('mobile.moreActions')" @click="onRowMoreClick($event, item)">···</button>
          </span>
        </div>
      </section>
      </div>
      </section>

      <div
        v-if="showChangesHistoryResizer"
        :class="['git-pane-resizer', 'git-pane-resizer-row', resizingSplit && 'is-active']"
        role="separator"
        aria-orientation="horizontal"
        :aria-label="t('git.resizeChangesHistory')"
        :title="t('git.resizeChangesHistory')"
        @pointerdown="startChangesHistoryResize"
        @dblclick="resetChangesHistoryRatio"
      />

      <slot name="history" />
    </div>

    <Teleport to="body">
      <div
        v-if="contextMenu"
        class="git-file-context-menu"
        :style="{ left: `${contextMenu.x}px`, top: `${contextMenu.y}px` }"
        @pointerdown.stop
        @contextmenu.prevent
      >
        <ActionButton
          v-if="contextMenu.item.scope !== 'staged'"
          variant="menu"
          :disabled="busy"
          @click="triggerMenuStage(contextMenu.item)"
        >
          {{ isGit ? t('git.stage') : t('git.addToVcs') }}
        </ActionButton>
        <ActionButton
          v-else-if="isGit"
          variant="menu"
          :disabled="busy"
          @click="triggerMenuUnstage(contextMenu.item)"
        >
          {{ t('git.unstage') }}
        </ActionButton>
        <ActionButton variant="menu" @click="copyRelPath(contextMenu.item)">
          {{ t('git.copyPath') }}
        </ActionButton>
        <DangerButton
          variant="menu"
          :disabled="busy"
          @click="triggerMenuDiscard(contextMenu.item)"
        >
          {{ contextMenu.item.scope === 'untracked' ? t('git.deleteUntracked') : t('git.discardChanges') }}
        </DangerButton>
      </div>
    </Teleport>
  </aside>
</template>
