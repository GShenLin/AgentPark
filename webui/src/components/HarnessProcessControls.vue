<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import ActionButton from './ActionButton.vue'
import { controlHarnessProcess } from '../harnessApi'
import {
  patchHarnessProcess,
  subscribeHarnessProcess,
  type HarnessProcessSubscription,
} from '../composables/useHarnessProcessStore'
import { t } from '../i18n'

const props = defineProps<{ nodeId: string; graphId: string }>()
const subscription = shallowRef<HarnessProcessSubscription | null>(null)
const actionError = ref('')
const pending = ref<'start' | 'stop' | ''>('')
let disposed = false
let generation = 0
let actionGeneration = 0

const state = computed(() => subscription.value?.state.value ?? null)
const error = computed(() => actionError.value || subscription.value?.error.value || '')

function bind(graphId: string, nodeId: string) {
  subscription.value?.release()
  subscription.value = graphId && nodeId ? subscribeHarnessProcess(graphId, nodeId) : null
}

async function act(action: 'start' | 'stop') {
  pending.value = action
  actionError.value = ''
  const version = generation
  const actionVersion = ++actionGeneration
  try {
    const result = await controlHarnessProcess(props.nodeId, props.graphId, action)
    if (!disposed && version === generation && actionVersion === actionGeneration) {
      patchHarnessProcess(result)
    }
  } catch (value) {
    if (!disposed && version === generation && actionVersion === actionGeneration) {
      actionError.value = value instanceof Error ? value.message : String(value)
    }
  } finally {
    if (version === generation && actionVersion === actionGeneration) pending.value = ''
  }
}

watch(() => [props.nodeId, props.graphId] as const, ([nodeId, graphId]) => {
  generation++
  actionError.value = ''
  pending.value = ''
  bind(graphId, nodeId)
}, { immediate: true })

onBeforeUnmount(() => {
  disposed = true
  subscription.value?.release()
  subscription.value = null
})
</script>

<template>
  <div class="harness-process-controls">
    <div class="process-actions">
      <span role="status">{{ t('harness.process.label') }} · {{ state ? t(`harness.process.${state.state}`) : t('harness.checking') }}</span>
      <ActionButton v-if="!state || ['stopped', 'error'].includes(state.state)" compact
        :disabled="!state || !!pending" :title="t('harness.process.startHint')" @pointerdown.stop @click.stop="act('start')">
        {{ pending === 'start' ? t('harness.process.starting') : t('harness.process.start') }}
      </ActionButton>
      <ActionButton v-else compact :disabled="pending === 'stop' || state.state === 'stopping'"
        :title="t('harness.process.stopHint')" @pointerdown.stop @click.stop="act('stop')">
        {{ pending === 'stop' ? t('harness.process.stopping') : t('harness.process.stop') }}
      </ActionButton>
    </div>
    <p v-if="error || state?.error" role="alert">{{ error || state?.error }}</p>
  </div>
</template>

<style scoped>
.harness-process-controls { margin: 4px 12px 8px; font-size: 12px; min-width: 0; }
.process-actions { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
p { color: var(--danger-color, #dc6565); overflow-wrap: anywhere; margin: 6px 0 0; }
</style>
