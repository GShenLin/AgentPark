<script setup lang="ts">
import type { TurnTokenUsage } from '../apiTypes'
import { t } from '../i18n'

defineProps<{ usage?: TurnTokenUsage }>()

const metrics = [
  { key: 'input_tokens', label: 'memory.turnInputTokens' },
  { key: 'output_tokens', label: 'memory.turnOutputTokens' },
] as const
</script>

<template>
  <div v-if="usage" class="turn-token-usage" :aria-label="t('memory.turnTokenUsage')">
    <span v-for="metric in metrics" :key="metric.key" class="turn-token-metric">
      <span>{{ t(metric.label) }}</span>
      <strong>{{ usage[metric.key].total?.toLocaleString() ?? t('settingsDetail.noTokenUsage') }}</strong>
      <small v-if="usage[metric.key].reported_rounds > 0 && usage[metric.key].reported_rounds < usage.model_round_count">
        {{ t('settingsDetail.partialTokenUsage', { reported: usage[metric.key].reported_rounds, rounds: usage.model_round_count }) }}
      </small>
    </span>
  </div>
</template>

<style scoped>
.turn-token-usage { display: flex; flex-wrap: wrap; gap: 6px 18px; padding: 5px 10px; color: var(--text-secondary); font-size: 11px; }
.turn-token-metric { display: inline-flex; flex-wrap: wrap; align-items: baseline; gap: 5px; }
.turn-token-metric strong { color: inherit; font-weight: 500; font-variant-numeric: tabular-nums; }
.turn-token-metric small { font-size: inherit; }
</style>
