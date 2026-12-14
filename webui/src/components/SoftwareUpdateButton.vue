<script setup lang="ts">
import { computed, onMounted, onScopeDispose, ref } from 'vue'
import { getActiveApiBase, requestApiJson } from '../api'
import { getSoftwareUpdateInfo, type SoftwareUpdateInfo, type SoftwareUpdateJob } from '../softwareUpdateApi'
import { t } from '../i18n'
import ActionButton from './ActionButton.vue'

const props = defineProps<{ detail?: boolean }>()
const info = ref<SoftwareUpdateInfo>()
const job = ref<SoftwareUpdateJob | null>(null)
const sending = ref(false)
const error = ref('')
const reconnecting = ref(false)
const active = computed(() => !!job.value && !['updated', 'current', 'failed'].includes(job.value.phase))
const feedback = computed(() => {
  if (error.value) return error.value
  if (reconnecting.value) return t('update.reconnecting')
  const state = job.value
  if (!state) return ''
  if (state.phase === 'failed') return state.error
  return t('update.' + state.phase, { version: state.version ?? '', index: state.index ?? '', total: state.total ?? '' })
})
let firstVersion: number | null = null
let timer: ReturnType<typeof setTimeout>
let disposed = false
function poll() {
  clearTimeout(timer)
  if (!disposed) timer = setTimeout(refresh, 1200)
}
async function refresh() {
  try {
    const result = await getSoftwareUpdateInfo()
    if (disposed) return
    firstVersion ??= result.version
    info.value = result
    job.value = result.job
    reconnecting.value = false
    error.value = ''
    if (result.version !== firstVersion && result.job?.phase === 'updated') {
      window.location.reload()
      return
    }
  } catch (exc) {
    if (active.value) reconnecting.value = true
    else error.value = String(exc)
  }
  if (active.value) poll()
}
async function update() {
  if (sending.value || active.value) return
  sending.value = true
  error.value = ''
  try {
    job.value = await requestApiJson(getActiveApiBase(), '/api/system/update/install', { method: 'POST' })
    poll()
  } catch (exc) { error.value = String(exc) }
  finally { sending.value = false }
}
onMounted(refresh)
onScopeDispose(() => { disposed = true; clearTimeout(timer) })
</script>

<template>
  <p v-if="props.detail && info?.version">{{ t('update.version') }} {{ info.version }}</p>
  <ActionButton v-if="info?.available" :variant="props.detail ? 'primary' : 'menu'"
    :disabled="sending || active" @click="update">{{ t('update.action') }}</ActionButton>
  <p v-else-if="props.detail && info">{{ t('update.local') }}</p>
  <small v-if="feedback && (props.detail || info?.available)" role="status" aria-live="polite">{{ feedback }}</small>
</template>
