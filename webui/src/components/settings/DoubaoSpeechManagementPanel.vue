<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import { computed, ref, watch } from 'vue'
import { runDoubaoSpeechManagement } from '../../doubaoSpeechManagementApi'
import ActionButton from '../ActionButton.vue'
import ExpandableTextarea from '../ExpandableTextarea.vue'
import FormSelect from '../FormSelect.vue'

const props = defineProps<{ providerId: string }>()

const operations = [
  ['list_speakers', 'settingsDetail.listSpeakers'],
  ['clone_voice', 'settingsDetail.cloneVoice'],
  ['get_voice', 'settingsDetail.queryVoice'],
  ['upgrade_voice', 'settingsDetail.upgradeVoice'],
  ['design_voice', 'settingsDetail.designVoice'],
] as const

const templates: Record<string, Record<string, unknown>> = {
  list_speakers: { ResourceIDs: ['seed-tts-2.0'] },
  clone_voice: {
    speaker_id: '',
    audio: { data: '', format: 'wav' },
    text: '',
    language: 0,
    extra_params: { demo_text: '', enable_audio_denoise: false, disable_volume_normalization: false },
  },
  get_voice: { speaker_id: '' },
  upgrade_voice: { speaker_id: '' },
  design_voice: { speaker_id: '', text: '', prompt: { text_prompt: '' } },
}

const operation = ref('list_speakers')
const payloadText = ref('')
const resultText = ref('')
const error = ref('')
const busy = ref(false)
const selectedFileName = ref('')
const indexedSpeakerCount = ref(0)
const selectedLabel = computed(() => t(operations.find(([value]) => value === operation.value)?.[1] || operation.value))

function resetPayload() {
  payloadText.value = JSON.stringify(templates[operation.value] || {}, null, 2)
  resultText.value = ''
  error.value = ''
  selectedFileName.value = ''
  indexedSpeakerCount.value = 0
}

watch(operation, resetPayload, { immediate: true })

async function attachCloneAudio(file: File | null) {
  selectedFileName.value = file?.name || ''
  if (!file) return
  if (file.size > 10 * 1024 * 1024) {
    error.value = 'Voice-clone audio must not exceed 10 MB.'
    return
  }
  const dataUrl = await new Promise<string>((resolve, reject) => {
    const reader = new FileReader()
    reader.addEventListener('load', () => resolve(String(reader.result || '')), { once: true })
    reader.addEventListener('error', () => reject(reader.error || new Error('Failed to read audio file.')), { once: true })
    reader.readAsDataURL(file)
  })
  const payload = parsePayload()
  const extension = file.name.split('.').pop()?.toLowerCase() || 'wav'
  payload.audio = { data: dataUrl.slice(dataUrl.indexOf(',') + 1), format: extension }
  payloadText.value = JSON.stringify(payload, null, 2)
}

function parsePayload() {
  let parsed: unknown
  try {
    parsed = JSON.parse(payloadText.value)
  } catch (cause) {
    throw new Error(`Payload is not valid JSON: ${cause instanceof Error ? cause.message : String(cause)}`)
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('Payload must be a JSON object.')
  }
  return parsed as Record<string, unknown>
}

async function execute() {
  error.value = ''
  resultText.value = ''
  busy.value = true
  try {
    const response = await runDoubaoSpeechManagement(props.providerId, operation.value, parsePayload())
    resultText.value = JSON.stringify(response.result, null, 2)
    indexedSpeakerCount.value = Number(response.speaker_option_count || 0)
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <section class="speech-management">
    <div class="management-head">
      <div>
        <strong>{{ t('settingsDetail.speechManagement') }}</strong>
        <small>{{ t('settingsDetail.speechManagementHint') }}</small>
      </div>
      <ActionButton compact :disabled="busy" @click="resetPayload">{{ t('settingsDetail.resetPayload') }}</ActionButton>
    </div>
    <div class="management-grid">
      <label>
        <span>{{ t('settingsDetail.operation') }}</span>
        <FormSelect v-model="operation" :disabled="busy">
          <option v-for="([value, label]) in operations" :key="value" :value="value">{{ t(label) }}</option>
        </FormSelect>
      </label>
      <label v-if="operation === 'clone_voice'">
        <span>{{ t('settingsDetail.trainingAudio') }}</span>
        <input type="file" accept="audio/*,.wav,.mp3,.ogg,.m4a,.aac,.pcm" :disabled="busy" @change="attachCloneAudio(($event.target as HTMLInputElement).files?.[0] || null)" />
        <small v-if="selectedFileName">{{ selectedFileName }}</small>
      </label>
    </div>
    <label>
      <span>{{ t('settingsDetail.operationPayload', { operation: selectedLabel }) }}</span>
      <ExpandableTextarea
        v-model="payloadText"
        :title="t('settingsDetail.speechPayload')"
        :aria-label="t('settingsDetail.speechPayload')"
        min-height="150px"
        spellcheck="false"
        :disabled="busy"
      />
    </label>
    <div class="management-actions">
      <ActionButton variant="primary" :disabled="busy || !providerId" @click="execute">{{ t(busy ? 'settingsDetail.running' : 'settingsDetail.runOperation') }}</ActionButton>
      <small>{{ t('settingsDetail.speechCredentials') }}</small>
    </div>
    <p v-if="error" class="management-error">{{ appErrorMessage(error) }}</p>
    <p v-if="indexedSpeakerCount" class="management-success">
      {{ t('settingsDetail.indexedSpeakers', { count: indexedSpeakerCount }) }}
    </p>
    <label v-if="resultText">
      <span>{{ t('settingsDetail.result') }}</span>
      <ExpandableTextarea
        :model-value="resultText"
        :title="t('settingsDetail.speechResult')"
        :aria-label="t('settingsDetail.speechResult')"
        min-height="150px"
        spellcheck="false"
        readonly
      />
    </label>
  </section>
</template>

<style scoped>
.speech-management { display: flex; flex-direction: column; gap: 10px; padding: 12px; border: 1px solid var(--border-light); border-radius: 10px; background: var(--settings-card, var(--bg-secondary)); }
.management-head, .management-actions { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.management-head > div { display: flex; flex-direction: column; gap: 3px; }
.management-head small, .management-actions small, label small { color: var(--text-secondary); }
.management-grid { display: grid; grid-template-columns: repeat(2, minmax(220px, 1fr)); gap: 12px; }
label { display: flex; flex-direction: column; gap: 5px; color: var(--text-primary); font-size: 12px; }
input[type='file'] { width: 100%; min-height: var(--ui-control-height, 36px); box-sizing: border-box; border: 1px solid var(--ui-control-border, rgba(148, 163, 184, .24)); border-radius: var(--ui-control-radius, 8px); padding: 7px var(--ui-control-padding-x, 10px); color: var(--ui-control-text, rgba(226, 232, 240, .96)); background: var(--ui-control-background, rgba(2, 6, 23, .5)); font: inherit; }
.management-error { margin: 0; color: rgba(254, 202, 202, .96); font-size: 12px; overflow-wrap: anywhere; }
.management-success { margin: 0; color: rgba(134, 239, 172, .96); font-size: 12px; }
@media (max-width: 900px) { .management-grid { grid-template-columns: 1fr; } .management-head, .management-actions { align-items: flex-start; flex-direction: column; } }
</style>
