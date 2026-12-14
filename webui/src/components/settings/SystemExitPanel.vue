<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import { ref } from 'vue'
import { exitServer } from '../../api'
import DangerButton from '../DangerButton.vue'

const exiting = ref(false)
const status = ref('')
const error = ref('')

async function requestExit() {
  if (exiting.value) return
  const confirmed = window.confirm(t('settingsDetail.exitBackendConfirm'))
  if (!confirmed) return
  exiting.value = true
  status.value = ''
  error.value = ''
  try {
    await exitServer()
    status.value = t('settingsDetail.exitRequested')
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc || t('settingsDetail.exitFailed'))
    exiting.value = false
  }
}
</script>

<template>
  <div class="system-exit-panel">
    <section class="exit-section">
      <h2>{{ t('settings.exit') }}</h2>
      <DangerButton :disabled="exiting" @click="requestExit">
        {{ t(exiting ? 'settingsDetail.exiting' : 'settingsDetail.exitBackend') }}
      </DangerButton>
      <div v-if="status" class="exit-status">{{ status }}</div>
      <div v-if="error" class="exit-error">{{ appErrorMessage(error) }}</div>
    </section>
  </div>
</template>

<style scoped>
.system-exit-panel {
  flex: 1;
  min-height: 0;
}

.exit-section {
  max-width: 520px;
  border: 1px solid var(--border-subtle);
  border-radius: 8px;
  padding: 18px;
  background: var(--bg-secondary);
}

.exit-section h2 {
  margin: 0 0 16px;
  color: var(--text-primary);
  font-size: var(--settings-heading-size, var(--desktop-section-size));
  font-weight: 600;
}

.exit-status,
.exit-error {
  margin-top: 14px;
  font-size: var(--settings-control-size, var(--desktop-control-size));
}

.exit-status {
  color: var(--accent-green);
}

.exit-error {
  color: var(--ui-danger-text);
}
</style>
