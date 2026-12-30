<script setup lang="ts">
import type { GitHistoryCommit, ResolvedVcsProvider } from '../../api/git'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import DangerButton from '../DangerButton.vue'
import type { GitFileSelection } from './types'

export type GitPendingConfirm =
  | { kind: 'discard'; file: GitFileSelection }
  | { kind: 'untrack'; file: GitFileSelection }
  | { kind: 'pull' }
  | { kind: 'close-unsaved' }
  | { kind: 'switch-unsaved'; file: GitFileSelection; openEdit?: boolean }
  | { kind: 'switch-commit-unsaved'; commit: GitHistoryCommit }
  | { kind: 'switch-vcs-unsaved'; vcs: ResolvedVcsProvider }

defineProps<{
  pending: GitPendingConfirm
  isWorking: boolean
}>()

const emit = defineEmits<{
  (event: 'cancel'): void
  (event: 'confirm'): void
}>()
</script>

<template>
  <div class="git-confirm-backdrop" @mousedown.self="emit('cancel')">
    <div class="git-confirm-card" role="alertdialog" aria-modal="true">
      <template v-if="pending.kind === 'discard'">
        <h3>{{ pending.file.scope === 'untracked' ? t('git.confirmDeleteUntrackedTitle') : t('git.confirmDiscardTitle') }}</h3>
        <p>
          {{
            pending.file.scope === 'untracked'
              ? t('git.confirmDeleteUntrackedBody', { path: pending.file.path })
              : t('git.confirmDiscardBody', { path: pending.file.path })
          }}
        </p>
        <p v-if="isWorking" class="git-confirm-warn">{{ t('git.confirmWorkingExtra') }}</p>
        <div class="git-confirm-actions">
          <ActionButton compact @click="emit('cancel')">{{ t('common.cancel') }}</ActionButton>
          <DangerButton compact @click="emit('confirm')">
            {{ pending.file.scope === 'untracked' ? t('git.deleteUntracked') : t('git.discardChanges') }}
          </DangerButton>
        </div>
      </template>
      <template v-else-if="pending.kind === 'untrack'">
        <h3>{{ t('git.confirmUntrackTitle') }}</h3>
        <p>{{ t('git.confirmUntrackBody', { path: pending.file.path }) }}</p>
        <p v-if="isWorking" class="git-confirm-warn">{{ t('git.confirmWorkingExtra') }}</p>
        <div class="git-confirm-actions">
          <ActionButton compact @click="emit('cancel')">{{ t('common.cancel') }}</ActionButton>
          <DangerButton compact @click="emit('confirm')">{{ t('git.stopTrackingKeepLocal') }}</DangerButton>
        </div>
      </template>
      <template v-else-if="pending.kind === 'pull'">
        <h3>{{ t('git.confirmPullWorkingTitle') }}</h3>
        <p>{{ t('git.confirmPullWorkingBody') }}</p>
        <div class="git-confirm-actions">
          <ActionButton compact @click="emit('cancel')">{{ t('common.cancel') }}</ActionButton>
          <ActionButton variant="primary" compact @click="emit('confirm')">{{ t('git.pull') }}</ActionButton>
        </div>
      </template>
      <template v-else-if="pending.kind === 'switch-unsaved' || pending.kind === 'switch-commit-unsaved' || pending.kind === 'switch-vcs-unsaved'">
        <h3>{{ t('git.confirmSwitchUnsavedTitle') }}</h3>
        <p>{{ t('git.confirmSwitchUnsavedBody') }}</p>
        <div class="git-confirm-actions">
          <ActionButton compact @click="emit('cancel')">{{ t('common.cancel') }}</ActionButton>
          <DangerButton compact @click="emit('confirm')">{{ t('git.discardAndSwitch') }}</DangerButton>
        </div>
      </template>
      <template v-else>
        <h3>{{ t('git.confirmCloseUnsavedTitle') }}</h3>
        <p>{{ t('git.confirmCloseUnsavedBody') }}</p>
        <div class="git-confirm-actions">
          <ActionButton compact @click="emit('cancel')">{{ t('common.cancel') }}</ActionButton>
          <DangerButton compact @click="emit('confirm')">{{ t('git.discardAndClose') }}</DangerButton>
        </div>
      </template>
    </div>
  </div>
</template>
