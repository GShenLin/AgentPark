<script setup lang="ts">
import { t } from '../../i18n'
import { appErrorMessage } from '../../appErrorMessage'
import { onWatcherCleanup, ref, watch } from 'vue'
import { getActiveApiBase, requestApiJson } from '../../api'
import ActionButton from '../ActionButton.vue'

type QuotaWindow = {
  id: string
  remainingPercent: number
  windowSeconds: number | null
  resetsAt: number | null
}

const props = defineProps<{ accountId: string; revision: number }>()
const windows = ref<QuotaWindow[]>([])
const checkedAt = ref(0)
const busy = ref(false)
const error = ref('')
const requested = ref(0)

watch(() => [props.accountId, props.revision, requested.value], async () => {
  const abort = new AbortController()
  onWatcherCleanup(() => abort.abort())
  busy.value = true
  error.value = ''
  try {
    const path = `/api/provider-auth/codex/accounts/${encodeURIComponent(props.accountId)}/quota`
    const result = await requestApiJson(getActiveApiBase(), path, { signal: abort.signal }) as {
      windows: QuotaWindow[]
      checkedAt: number
    }
    if (abort.signal.aborted) return
    windows.value = result.windows
    checkedAt.value = result.checkedAt
  } catch (cause) {
    if (!abort.signal.aborted) error.value = (cause as Error).message
  } finally {
    if (!abort.signal.aborted) busy.value = false
  }
}, { immediate: true })

function windowLabel(window: QuotaWindow) {
  const seconds = window.windowSeconds
  if (!seconds) return window.id === 'primary_window' ? '主要额度' : '次要额度'
  if (seconds % 86400 === 0) return `${seconds / 86400} 天`
  if (seconds % 3600 === 0) return `${seconds / 3600} 小时`
  if (seconds % 60 === 0) return `${seconds / 60} 分钟`
  return `${seconds} 秒`
}
</script>

<template>
  <div class="codex-quota">
    <div v-if="windows.length" class="codex-quota-windows">
      <small v-for="window in windows" :key="window.id">
        {{ windowLabel(window) }}{{ t('settingsContent.quota.remaining') }} {{ window.remainingPercent }}%
        <span v-if="window.resetsAt"> · {{ new Date(window.resetsAt * 1000).toLocaleString() }} {{ t('settingsContent.quota.resets') }}</span>
      </small>
      <small v-if="error && checkedAt">{{ t('settingsContent.quota.lastChecked') }} {{ new Date(checkedAt * 1000).toLocaleString() }}</small>
    </div>
    <small v-else-if="checkedAt && !error">{{ t('settingsContent.quota.noWindow') }}</small>
    <small v-if="error" role="status">{{ appErrorMessage(error) }}</small>
    <ActionButton compact type="button" :disabled="busy" @click="requested += 1">
      {{ busy ? t('settingsContent.quota.checking') : t('settingsContent.quota.refresh') }}
    </ActionButton>
  </div>
</template>

<style scoped>
.codex-quota {
  display: flex;
  flex: 1 0 100%;
  flex-wrap: wrap;
  align-items: center;
  gap: 5px 12px;
}

.codex-quota-windows {
  display: flex;
  flex-wrap: wrap;
  gap: 5px 12px;
}
</style>
