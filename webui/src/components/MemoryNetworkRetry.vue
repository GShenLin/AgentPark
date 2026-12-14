<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import { t } from '../i18n'
import type { NetworkRetry } from '../liveActivity'

const props = defineProps<{ retry: NetworkRetry }>()
const seconds = ref(Math.max(0, Math.ceil((props.retry.retryAtMs - Date.now()) / 1000)))

onMounted(() => {
  watch(() => props.retry.retryAtMs, (deadline, _, onCleanup) => {
    let timer: ReturnType<typeof setTimeout> | undefined
    function tick() {
      const remainingMs = deadline - Date.now()
      seconds.value = Math.max(0, Math.ceil(remainingMs / 1000))
      if (remainingMs > 0) timer = setTimeout(tick, remainingMs - (seconds.value - 1) * 1000)
    }
    onCleanup(() => clearTimeout(timer))
    tick()
  }, { immediate: true })
})
</script>

<template>
  <div class="turn-network-retry" :class="{ 'model-recovery': retry.reason === 'model_unavailable' }">
    <template v-if="retry.reason === 'model_unavailable'">
      <div class="retry-heading">
        <strong>{{ t('memory.modelRecoveryWaiting') }}</strong>
        <span :role="seconds ? 'timer' : 'status'">
          {{ t(seconds ? 'memory.modelRecoveryCountdown' : 'memory.modelRecoveryInFlight', { attempt: retry.attempt, seconds }) }}
        </span>
      </div>
      <div>{{ t('memory.modelRecoveryDetails') }}</div>
    </template>
    <div v-else :role="seconds ? 'timer' : 'status'">
      {{ t(seconds ? 'memory.networkRetryCountdown' : 'memory.networkRetryInFlight', {
        attempt: retry.attempt, maxRetries: retry.maxRetries, seconds,
      }) }}
    </div>
    <div v-if="retry.error" class="retry-error">{{ retry.error }}</div>
  </div>
</template>

<style scoped>
.turn-network-retry { padding: 8px 10px; border: 1px dashed var(--border-light); border-radius: 8px; color: var(--text-secondary); font-size: 12px; }
.model-recovery { order: 1; border-style: solid; border-inline-start: 3px solid #d99b28; line-height: 1.5; }
.retry-heading { display: flex; flex-wrap: wrap; gap: 0 10px; color: var(--text-primary); font-variant-numeric: tabular-nums; }
.retry-error { margin-top: 2px; overflow-wrap: anywhere; }
</style>
