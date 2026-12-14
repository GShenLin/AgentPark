<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import { ref } from 'vue'

import { clearLogs } from '../../settingsApi'
import DangerButton from '../DangerButton.vue'
import FormTextInput from '../FormTextInput.vue'

const props = defineProps<{
  memoriesPath: string
  runtime?: {
    active_memories_root?: string
    configured_memories_root?: string
  }
}>()

const emit = defineEmits<{
  'update:memoriesPath': [value: string]
}>()

const clearing = ref(false)
const clearStatus = ref('')
const clearError = ref('')

async function handleClearLogs() {
  if (clearing.value) return
  const activeRoot = String(props.runtime?.active_memories_root || '').trim()
  const targetLabel = activeRoot || t('settingsDetail.memoryDirectory')
  const confirmed = window.confirm(t('settingsDetail.clearLogsConfirm', { path: targetLabel }))
  if (!confirmed) return

  clearing.value = true
  clearStatus.value = ''
  clearError.value = ''
  try {
    const result = await clearLogs()
    const lines = String(result.stdout || '').split(/\r?\n/).map((line) => line.trim()).filter(Boolean)
    clearStatus.value = lines[lines.length - 1] || t('settingsDetail.logsCleared')
  } catch (error: any) {
    clearError.value = String(error?.message || error)
  } finally {
    clearing.value = false
  }
}
</script>

<template>
  <section class="settings-group storage-group">
    <div class="storage-heading">
      <h2>{{ t('settingsDetail.storage') }}</h2>
      <DangerButton :disabled="clearing" @click="handleClearLogs">
        {{ t(clearing ? 'settingsDetail.clearingLogs' : 'settingsDetail.clearLogs') }}
      </DangerButton>
    </div>
    <div class="form-grid">
      <label>
        <span>{{ t('settingsDetail.memoriesDirectory') }}</span>
        <FormTextInput
          :model-value="memoriesPath"
          placeholder="C:\\AgentPark\\memories"
          @update:model-value="emit('update:memoriesPath', $event)"
        />
        <small>{{ t('settingsDetail.memoryDirectorySaved') }}</small>
        <small>{{ t('settingsDetail.absoluteMemoryDirectory') }}</small>
        <small v-if="props.runtime?.active_memories_root">{{ t('settingsDetail.currentPath', { path: props.runtime.active_memories_root }) }}</small>
        <small
          v-if="props.runtime?.configured_memories_root && props.runtime.configured_memories_root !== props.runtime.active_memories_root"
          class="pending-path"
        >
          {{ t('settingsDetail.pathAfterRestart', { path: props.runtime.configured_memories_root }) }}
        </small>
        <small>{{ t('settingsDetail.clearLogsHint') }}</small>
        <small v-if="clearStatus" class="clear-status" role="status">{{ clearStatus }}</small>
        <small v-if="clearError" class="clear-error" role="alert">{{ appErrorMessage(clearError) }}</small>
      </label>
    </div>
  </section>
</template>

<style scoped>
.storage-group {
  border: 1px solid var(--settings-line, var(--border-subtle));
  border-radius: 8px;
  padding: 12px;
  background: var(--settings-card, var(--bg-secondary));
}

.storage-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.storage-heading h2 {
  margin: 0 0 10px;
  font-size: 15px;
}

.form-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(220px, 1fr));
  gap: 12px;
}

label {
  display: flex;
  flex-direction: column;
  gap: 5px;
  color: var(--settings-ink, var(--text-primary));
  font-size: 12px;
}

label small {
  color: var(--settings-muted, var(--text-secondary));
  line-height: 1.45;
}

label small.pending-path {
  color: var(--accent-amber);
}

.clear-logs:disabled {
  cursor: wait;
  opacity: 0.58;
}

.clear-status {
  color: var(--accent-green);
}

.clear-error {
  color: var(--accent-red);
}

@media (max-width: 1120px) {
  .form-grid {
    grid-template-columns: 1fr;
  }
}
</style>
