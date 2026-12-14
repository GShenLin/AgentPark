<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import ActionButton from '../ActionButton.vue'
import HarnessCliInstallCard from './HarnessCliInstallCard.vue'
import { t } from '../../i18n'
import { ACCOUNT_MANAGED_HARNESS_IDS } from '../../nativeAccountApi'
import { checkHarness, getHarnessJob, listHarnesses, operateHarness, type HarnessInfo, type HarnessJob } from '../../harnessApi'

const emit = defineEmits<{
  openNode: [target: { graphId: string; nodeId: string }]
  openModelProvider: []
}>()
const harnesses = ref<HarnessInfo[]>([])
const jobs = ref<Record<string, HarnessJob>>({})
const pending = ref<Record<string, boolean>>({})
const error = ref('')
const loading = ref(false)
let disposed = false
let timer: ReturnType<typeof setTimeout> | undefined

const visibleHarnesses = computed(() => harnesses.value.filter(item => !ACCOUNT_MANAGED_HARNESS_IDS.has(item.id)))

function showError(value: unknown) {
  error.value = value instanceof Error ? value.message : String(value)
}
function update(value: HarnessInfo) {
  harnesses.value = harnesses.value.map(item => item.id === value.id ? value : item)
}
function schedulePoll() {
  if (timer) clearTimeout(timer)
  if (!disposed && Object.values(jobs.value).some(job => job.status === 'running')) timer = setTimeout(poll, 1500)
}
async function poll() {
  try {
    for (const job of Object.values(jobs.value).filter(item => item.status === 'running')) {
      const next = await getHarnessJob(job.id)
      if (disposed) return
      jobs.value[job.harness_id] = next
      if (next.status !== 'running') {
        if (next.harness) update(next.harness)
        update(await checkHarness(job.harness_id))
      }
    }
  } catch (value) { showError(value) }
  finally { schedulePoll() }
}
async function load() {
  loading.value = true
  error.value = ''
  try {
    const result = await listHarnesses()
    if (disposed) return
    harnesses.value = result.harnesses
    jobs.value = Object.fromEntries(result.jobs.map(job => [job.harness_id, job]))
    schedulePoll()
  } catch (value) { showError(value) }
  finally { loading.value = false }
}
async function act(id: string, action: 'check' | HarnessJob['action']) {
  pending.value[id] = true
  error.value = ''
  try {
    if (action === 'check') update(await checkHarness(id))
    else {
      jobs.value[id] = await operateHarness(id, action)
      schedulePoll()
    }
  } catch (value) { showError(value) }
  finally { pending.value[id] = false }
}
function busy(id: string) { return pending.value[id] || jobs.value[id]?.status === 'running' }
onMounted(load)
onBeforeUnmount(() => { disposed = true; if (timer) clearTimeout(timer) })
</script>

<template>
  <section class="harness-settings">
    <div class="harness-toolbar">
      <p>{{ t('harness.description') }}</p>
      <ActionButton compact :disabled="loading" @click="load">{{ t('settings.reload') }}</ActionButton>
    </div>
    <div class="harness-account-banner">
      <p class="harness-note">{{ t('harness.accountManagedNotice') }}</p>
      <ActionButton compact type="button" @click="emit('openModelProvider')">{{ t('harness.openAccountManagement') }}</ActionButton>
    </div>
    <p class="harness-note">{{ t('harness.installNote') }}</p>
    <p class="harness-note">{{ t('harness.process.updateHint') }}</p>
    <p v-if="error" role="alert" class="harness-error">{{ appErrorMessage(error) }}</p>
    <p v-if="loading">{{ t('harness.checking') }}</p>
    <div class="harness-grid">
      <HarnessCliInstallCard
        v-for="item in visibleHarnesses"
        :key="item.id"
        :item="item"
        :job="jobs[item.id]"
        :busy="busy(item.id)"
        @action="act(item.id, $event)"
        @open-node="emit('openNode', $event)"
      />
    </div>
  </section>
</template>

<style scoped>
.harness-settings { display: grid; align-content: start; gap: 16px; min-width: 0; }
.harness-toolbar, .harness-account-banner { display: flex; align-items: center; gap: 12px; justify-content: space-between; flex-wrap: wrap; }
.harness-account-banner { border: 1px solid var(--border-color, #8885); border-radius: 10px; padding: 10px 14px; }
.harness-toolbar p { margin: 0; }
.harness-note { opacity: .7; margin: 0; }
.harness-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(300px, 100%), 1fr)); gap: 16px; }
.harness-error { color: #dc6565; white-space: pre-wrap; overflow-wrap: anywhere; }
</style>
