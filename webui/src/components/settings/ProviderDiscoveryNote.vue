<script setup lang="ts">
import { t } from '../../i18n'
import type { ProviderLimitEntry } from '../../settingsApi'

defineProps<{ discovery: NonNullable<ProviderLimitEntry['model_discovery']> }>()
</script>

<template>
  <small v-if="discovery.client_version" class="client-version">
    {{ t('settingsDetail.codexClientVersion', { version: discovery.client_version }) }}
    <template v-if="discovery.client_version_source === 'local_cli'"> · {{ t('settingsDetail.localCli') }}</template>
    <template v-if="discovery.client_version_source === 'npm'"> · npm</template>
  </small>
  <small v-if="!discovery.supported && discovery.last_success_at" class="previous-list" role="status">
    {{ t('settingsDetail.previousModelList', { time: discovery.last_success_at }) }}
  </small>
</template>

<style scoped>
.client-version { color: var(--text-secondary); }
.previous-list { color: var(--text-primary); font-weight: 500; }
</style>
