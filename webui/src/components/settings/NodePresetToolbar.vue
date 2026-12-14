<script setup lang="ts">
import type { AgentProfile } from '../../api'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import DangerButton from '../DangerButton.vue'

defineProps<{
  profile: AgentProfile | null
  dirty: boolean
  loading: boolean
  saving: boolean
  canCreateAgent: boolean
  creatingAgent: boolean
  deleting: boolean
}>()

defineEmits<{
  delete: []
  reload: []
  save: []
  createAgent: []
}>()
</script>

<template>
  <div class="profile-toolbar">
    <div class="profile-heading">
      <strong>{{ profile?.name || t('settings.nodePreset') }}</strong>
      <span v-if="profile">{{ profile.id }} · {{ profile.node_type_id }}</span>
      <em v-if="dirty">{{ t('settings.unsaved') }}</em>
    </div>
    <div class="profile-actions">
      <DangerButton
        compact
        :disabled="!profile || loading || saving || deleting || creatingAgent"
        @click="$emit('delete')"
      >
        {{ t(deleting ? 'settingsDetail.deleting' : 'settingsDetail.deletePreset') }}
      </DangerButton>
      <ActionButton compact :disabled="loading || saving || deleting || creatingAgent" @click="$emit('reload')">{{ t('settings.reload') }}</ActionButton>
      <ActionButton
        variant="primary"
        compact
        :disabled="!dirty || loading || saving || deleting || creatingAgent"
        @click="$emit('save')"
      >
        {{ t(saving ? 'common.saving' : 'settingsDetail.savePreset') }}
      </ActionButton>
      <ActionButton compact :disabled="!profile || !canCreateAgent || loading || saving || deleting || creatingAgent"
        :title="!canCreateAgent ? t('settingsDetail.selectProjectForPreset') : undefined"
        @click="$emit('createAgent')">{{ t('board.createNode') }}</ActionButton>
    </div>
  </div>
</template>

<style scoped>
.profile-toolbar {
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  padding: 12px 16px;
  border-bottom: 1px solid var(--theme-panel-settings-panel-editor-border, var(--border-subtle));
  background: var(--theme-panel-settings-panel-editor-toolbar-background, var(--bg-secondary));
}

.profile-heading {
  min-width: 0;
  display: flex;
  align-items: baseline;
  gap: 8px;
}

.profile-heading strong,
.profile-heading span {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.profile-heading strong {
  color: var(--text-primary);
  font-size: 13px;
}

.profile-heading span {
  color: var(--text-tertiary);
  font: 11px/1.3 'Consolas', 'Menlo', monospace;
}

.profile-heading em {
  flex: 0 0 auto;
  color: #fcd34d;
  font-size: 11px;
  font-style: normal;
}

.profile-actions {
  display: flex;
  max-width: 100%;
  flex-wrap: wrap;
  gap: 8px;
}

@media (max-width: 960px) {
  .profile-toolbar {
    align-items: stretch;
    flex-direction: column;
  }

  .profile-actions {
    flex-wrap: wrap;
  }
}
</style>
