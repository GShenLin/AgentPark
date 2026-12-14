<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import {
  checkHarness,
  getHarnessJob,
  operateHarness,
  type HarnessInfo,
  type HarnessJob,
} from '../../harnessApi'
import ActionButton from '../ActionButton.vue'
import HarnessCliInstallCard from './HarnessCliInstallCard.vue'

const props = defineProps<{
  harnessId: string
  title?: string
}>()

const emit = defineEmits<{
  changed: []
  openNode: [target: { graphId: string; nodeId: string }]
}>()

const item = ref<HarnessInfo | null>(null)
const job = ref<HarnessJob | undefined>(undefined)
const loading = ref(false)
const pending = ref(false)
const error = ref('')
let disposed = false
let generation = 0
let timer: ReturnType<typeof setTimeout> | undefined

const busy = computed(() => loading.value || pending.value || job.value?.status === 'running')

function clearPoll() {
  if (timer) clearTimeout(timer)
  timer = undefined
}

function schedulePoll(scope: number) {
  clearPoll()
  if (!disposed && scope === generation && job.value?.status === 'running') {
    timer = setTimeout(() => void poll(scope), 1500)
  }
}

async function poll(scope: number) {
  const current = job.value
  if (!current || current.status !== 'running' || disposed || scope !== generation) return
  try {
    const next = await getHarnessJob(current.id)
    if (disposed || scope !== generation) return
    job.value = next
    if (next.status !== 'running') {
      if (next.harness) item.value = next.harness
      item.value = await checkHarness(props.harnessId)
      if (!disposed && scope === generation) emit('changed')
    }
  } catch (cause) {
    if (!disposed && scope === generation) {
      error.value = cause instanceof Error ? cause.message : String(cause)
    }
  } finally {
    schedulePoll(scope)
  }
}

async function load() {
  const targetId = props.harnessId
  if (!targetId) return
  const scope = ++generation
  clearPoll()
  loading.value = true
  error.value = ''
  job.value = undefined
  try {
    const result = await checkHarness(targetId)
    if (!disposed && scope === generation) {
      item.value = result
    }
  } catch (cause) {
    if (!disposed && scope === generation) {
      item.value = null
      error.value = cause instanceof Error ? cause.message : String(cause)
    }
  } finally {
    if (scope === generation) loading.value = false
  }
}

async function handleAction(action: 'check' | HarnessJob['action']) {
  const targetId = props.harnessId
  if (!targetId || busy.value) return
  const scope = generation
  pending.value = true
  error.value = ''
  try {
    if (action === 'check') {
      const next = await checkHarness(targetId)
      if (!disposed && scope === generation) item.value = next
    } else {
      const started = await operateHarness(targetId, action)
      if (!disposed && scope === generation) {
        job.value = started
        schedulePoll(scope)
      }
    }
  } catch (cause) {
    if (!disposed && scope === generation) {
      error.value = cause instanceof Error ? cause.message : String(cause)
    }
  } finally {
    if (scope === generation) pending.value = false
  }
}

watch(() => props.harnessId, () => {
  item.value = null
  void load()
}, { immediate: true })

onBeforeUnmount(() => {
  disposed = true
  clearPoll()
})
</script>

<template>
  <div class="account-cli-manager">
    <h4 v-if="title">{{ title }}</h4>
    <p v-if="loading && !item" class="cli-muted">{{ t('harness.checking') }}</p>
    <div v-else-if="error && !item" class="cli-error-row">
      <p role="alert" class="cli-error">{{ appErrorMessage(error) }}</p>
      <ActionButton compact type="button" :disabled="busy" @click="load">{{ t('harness.check') }}</ActionButton>
    </div>
    <template v-else-if="item">
      <p v-if="error" role="alert" class="cli-error">{{ appErrorMessage(error) }}</p>
      <HarnessCliInstallCard
        :item="item"
        :job="job"
        :busy="busy"
        @action="handleAction"
        @open-node="emit('openNode', $event)"
      />
    </template>
  </div>
</template>

<style scoped>
.account-cli-manager { display: grid; gap: 8px; }
.account-cli-manager h4 { margin: 0; }
.cli-muted { margin: 0; font-size: 12px; opacity: 0.7; }
.cli-error { margin: 0; font-size: 12px; color: #dc6565; white-space: pre-wrap; overflow-wrap: anywhere; }
.cli-error-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
</style>
