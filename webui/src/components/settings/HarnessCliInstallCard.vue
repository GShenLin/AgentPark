<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import type { HarnessInfo, HarnessJob } from '../../harnessApi'
import ActionButton from '../ActionButton.vue'
import HarnessProcesses from './HarnessProcesses.vue'

withDefaults(defineProps<{
  item: HarnessInfo
  job?: HarnessJob
  busy: boolean
  showProcesses?: boolean
}>(), {
  showProcesses: true,
})

const emit = defineEmits<{
  action: [action: 'check' | HarnessJob['action']]
  openNode: [target: { graphId: string; nodeId: string }]
}>()
</script>

<template>
  <article class="harness-card">
    <div class="harness-title">
      <a :href="item.homepage" target="_blank" rel="noopener noreferrer">{{ item.name }}</a>
      <span :class="['harness-status', item.status]">{{ busy ? t('harness.running') : t(`harness.status.${item.status}`) }}</span>
    </div>
    <dl>
      <dt>{{ t('harness.version') }}</dt><dd>{{ item.version || '—' }}</dd>
      <template v-if="item.latest_version">
        <dt>{{ t('harness.latestVersion') }}</dt><dd>{{ item.latest_version }}</dd>
      </template>
      <dt>{{ t('harness.source') }}</dt><dd>{{ t(`harness.source.${item.source}`) }}</dd>
      <dt>{{ t('harness.package') }}</dt><dd>{{ item.package }}</dd>
      <template v-if="item.node_type !== 'provider_account_cli'">
        <dt>{{ t('harness.node') }}</dt><dd>{{ item.name }}</dd>
      </template>
    </dl>
    <p v-if="item.executable_path" class="harness-path">{{ item.executable_path }}</p>
    <p v-if="item.error" role="alert" class="harness-error">{{ appErrorMessage(item.error) }}</p>
    <p v-if="item.update_status === 'available'" class="harness-update" role="status">{{ t('harness.updateAvailable') }}</p>
    <p v-else-if="item.update_status === 'current'" class="harness-note">{{ t('harness.upToDate') }}</p>
    <p v-else-if="item.update_status === 'error'" role="alert" class="harness-error">{{ t('harness.updateCheckFailed') }} {{ appErrorMessage(item.update_error) }}</p>
    <p v-if="item.update_status === 'available' && item.upgrade_error" role="alert" class="harness-error">{{ appErrorMessage(item.upgrade_error) }}</p>
    <p v-if="job?.status === 'failed'" role="alert" class="harness-error">{{ job.error }}</p>
    <p v-if="job?.status === 'completed'" role="status">{{ t('harness.completed') }}</p>
    <p v-for="failure in job?.restore_errors || []" :key="failure.node_id" role="alert" class="harness-error">{{ t('harness.process.restoreFailed') }} {{ failure.node_id }}: {{ appErrorMessage(failure.error) }}</p>
    <div class="harness-actions">
      <ActionButton compact :disabled="busy" @click="emit('action', 'check')">{{ t('harness.check') }}</ActionButton>
      <ActionButton v-if="item.update_status === 'available' && item.status === 'ready'" compact variant="primary" :disabled="busy || !item.can_upgrade" @click="emit('action', 'upgrade')">{{ t('harness.upgrade') }}</ActionButton>
      <ActionButton v-else-if="item.source !== 'external' || item.status !== 'ready'" compact :variant="item.source === 'managed' ? 'default' : 'primary'" :disabled="busy" @click="emit('action', 'install')">{{ item.source === 'managed' ? t('harness.reinstall') : t('harness.install') }}</ActionButton>
      <ActionButton compact :disabled="busy || !item.can_uninstall" @click="emit('action', 'uninstall')">{{ t('harness.uninstall') }}</ActionButton>
    </div>
    <details v-if="job?.output"><summary>{{ t('harness.output') }}</summary><pre>{{ job.output }}</pre></details>
    <HarnessProcesses v-if="showProcesses && item.node_type !== 'provider_account_cli'" :harness-id="item.id" :updating="busy" @open-node="emit('openNode', $event)" />
  </article>
</template>

<style scoped>
.harness-card { border: 1px solid var(--border-color, #8885); border-radius: 12px; padding: 16px; min-width: 0; }
.harness-title, .harness-actions { display: flex; align-items: center; gap: 12px; justify-content: space-between; }
.harness-title a { color: inherit; font-size: var(--settings-heading-size, var(--desktop-section-size)); font-weight: 600; }
.harness-note { opacity: .7; margin: 6px 0 0; }
.harness-status { font-size: 12px; border-radius: 20px; padding: 4px 10px; background: #8882; }
.harness-status.ready { color: var(--accent-green); background: color-mix(in srgb, var(--accent-green) 10%, var(--bg-primary)); }
.harness-update { color: #299769; margin: 6px 0 0; }
.harness-error, .harness-status.error { color: #dc6565; white-space: pre-wrap; overflow-wrap: anywhere; }
.harness-error { margin: 6px 0 0; }
dl { display: grid; grid-template-columns: auto 1fr; gap: 8px 16px; font-size: 13px; margin: 12px 0; }
dt { opacity: .65; } dd { margin: 0; overflow-wrap: anywhere; }
.harness-path { font-size: 12px; opacity: .65; overflow-wrap: anywhere; margin: 6px 0 0; }
.harness-actions { justify-content: flex-start; flex-wrap: wrap; margin-top: 14px; }
details { margin-top: 12px; } pre { white-space: pre-wrap; overflow-wrap: anywhere; font-size: 12px; }
</style>
