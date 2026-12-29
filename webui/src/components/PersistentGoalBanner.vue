<script setup lang="ts">
import { computed } from 'vue'
import { t } from '../i18n'
import ActionButton from './ActionButton.vue'

const props = defineProps<{
  active: boolean
  goalText: string
  status: string
  turnCount?: number | null
  reason?: string
  hasPersistedGoal?: boolean
  disabled?: boolean
}>()

defineEmits<{
  stop: []
}>()

const KNOWN_GOAL_STATUSES = new Set(['active', 'armed', 'completed', 'stopped', 'failed', 'paused'])

const normalizedStatus = computed(() => {
  const raw = String(props.status || '').trim().toLowerCase()
  if (raw) return raw
  return props.goalText.trim() ? 'active' : 'armed'
})

const statusLabel = computed(() => {
  const status = normalizedStatus.value
  return KNOWN_GOAL_STATUSES.has(status) ? t(`goal.status.${status}`) : status
})

const displayText = computed(() => {
  const text = String(props.goalText || '').trim().replace(/\s+/g, ' ')
  return text || t('goal.armedSummary')
})

const fullTooltip = computed(() => {
  const parts = [displayText.value]
  if (props.reason?.trim()) parts.push(props.reason.trim())
  return parts.join(' — ')
})

const showTurnCount = computed(() => typeof props.turnCount === 'number' && Number.isFinite(props.turnCount))
const actionLabel = computed(() => t(props.hasPersistedGoal || props.goalText.trim() ? 'goal.stop' : 'goal.disable'))
</script>

<template>
  <aside
    v-if="active"
    class="persistent-goal-banner"
    role="status"
    :aria-label="t('goal.bannerLabel')"
    :data-goal-status="normalizedStatus"
  >
    <span class="goal-status-pill" :class="`status-${normalizedStatus}`">{{ statusLabel }}</span>
    <span class="goal-summary" :title="fullTooltip">{{ displayText }}</span>
    <span v-if="showTurnCount" class="goal-turn-count">{{ t('goal.turnCount', { count: turnCount! }) }}</span>
    <ActionButton compact class="goal-stop-button" :disabled="disabled" @click="$emit('stop')">
      {{ actionLabel }}
    </ActionButton>
  </aside>
</template>

<style scoped>
.persistent-goal-banner {
  display: flex;
  flex: 0 0 auto;
  flex-wrap: nowrap;
  align-items: center;
  gap: 8px;
  min-width: 0;
  padding: 5px 12px;
  border-bottom: 1px solid var(--border-subtle);
  background: color-mix(in srgb, var(--accent-blue, #3b82f6) 8%, var(--bg-secondary));
  color: var(--text-primary);
  font-size: 12px;
  line-height: 1.3;
}

.goal-status-pill {
  flex: 0 0 auto;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 700;
  white-space: nowrap;
  background: color-mix(in srgb, var(--accent-blue, #3b82f6) 16%, var(--bg-primary));
  color: var(--text-accent, #2563eb);
}

.goal-status-pill.status-armed,
.goal-status-pill.status-paused {
  background: color-mix(in srgb, var(--accent-amber, #f59e0b) 16%, var(--bg-primary));
  color: var(--accent-amber, #d97706);
}

.goal-status-pill.status-completed {
  background: color-mix(in srgb, var(--accent-green, #22c55e) 16%, var(--bg-primary));
  color: var(--accent-green, #16a34a);
}

.goal-status-pill.status-failed,
.goal-status-pill.status-stopped {
  background: var(--ui-danger-background, rgba(239, 68, 68, 0.14));
  color: var(--ui-danger-text, #ef4444);
}

.goal-summary {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 500;
}

.goal-turn-count {
  flex: 0 0 auto;
  color: var(--text-secondary);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.goal-stop-button {
  flex: 0 0 auto;
  white-space: nowrap;
  --ui-control-height-compact: 24px;
}
</style>
