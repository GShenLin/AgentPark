<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useMessageAttachments } from '../../composables/useMessageAttachments'
import { attachmentPreviewHref, isImageAttachment, type MessageAttachment } from '../../composables/messageAttachments'
import { t } from '../../i18n'
import type { CronJob, CronJobSettings, CronWorkspace } from '../../nodeCronApi'
import ActionButton from '../ActionButton.vue'
import ExpandableTextarea from '../ExpandableTextarea.vue'
import FormCheckbox from '../FormCheckbox.vue'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'
import ScheduledTaskFolderFields from '../ScheduledTaskFolderFields.vue'
import { changedCronTiming, cronTimingDraft, intervalUnits } from './cronScheduleEditor'

const props = withDefaults(defineProps<{
  job: CronJob | null; saving: boolean; workerId: string | null; workspace?: boolean; canSubmit?: boolean
}>(), {
  canSubmit: true,
})
const emit = defineEmits<{ save: [changes: Partial<CronJobSettings>]; cancel: []; dirty: [dirty: boolean]; uploading: [busy: boolean] }>()
const name = ref(props.job?.name ?? '')
const prompt = ref(props.job?.prompt ?? '')
const initialTiming = cronTimingDraft(props.job?.schedule, props.workspace ? 'daily' : 'at')
const timing = ref({ ...initialTiming })
const attachments = ref<MessageAttachment[]>(props.job?.attachments.map(file => ({ ...file })) ?? [])
const taskWorkspace = ref<CronWorkspace | null>(props.job?.workspace ?? null)
const picker = ref<HTMLInputElement | null>(null)
const uploadError = ref('')
const validationError = ref('')
const localTimezone = Intl.DateTimeFormat().resolvedOptions().timeZone
const executionDate = computed({
  get: () => timing.value.localAt.split('T')[0] || '',
  set: date => { timing.value.localAt = `${date}T${executionTime.value}` },
})
const executionTime = computed({
  get: () => timing.value.localAt.split('T')[1] || '',
  set: time => { timing.value.localAt = `${executionDate.value}T${time}` },
})
const { addFiles, paste, isUploading, remove } = useMessageAttachments({
  text: prompt, attachments, context: () => props.job?.id ?? '', onError: message => { uploadError.value = message },
})
const disabled = computed(() => props.saving || isUploading.value)
const folderReady = computed(() => taskWorkspace.value ? taskWorkspace.value.worker_id === props.workerId : !!props.job)
const workspaceChanged = computed(() => taskWorkspace.value?.path !== props.job?.workspace?.path
  || taskWorkspace.value?.worker_id !== props.job?.workspace?.worker_id)
const timingReady = computed(() => timing.value.kind === 'daily' ? !!timing.value.dailyTime
  : timing.value.kind !== 'at' || (!!executionDate.value && !!executionTime.value))
const dirty = computed(() => name.value !== (props.job?.name ?? '') || prompt.value !== (props.job?.prompt ?? '')
  || JSON.stringify(timing.value) !== JSON.stringify(initialTiming)
  || JSON.stringify(attachments.value) !== JSON.stringify(props.job?.attachments ?? [])
  || workspaceChanged.value)
watch(dirty, value => emit('dirty', value))
watch(isUploading, value => emit('uploading', value))

function receiveFiles(event: Event) {
  const input = event.currentTarget as HTMLInputElement
  uploadError.value = ''
  void addFiles(Array.from(input.files ?? []))
  input.value = ''
}

function pasteFiles(event: ClipboardEvent) {
  if (props.saving) return
  uploadError.value = ''
  void paste(event)
}

function save() {
  if (disabled.value || !props.canSubmit || !folderReady.value || !timingReady.value) return
  validationError.value = ''
  let schedule
  try {
    schedule = changedCronTiming(timing.value, props.job?.schedule)
  } catch (error) {
    if (!(error instanceof Error)) throw error
    validationError.value = t(error.message)
    return
  }
  if (attachments.value.length > 20) {
    validationError.value = t('nodeCron.attachmentLimit')
    return
  }
  const files = attachments.value.map(file => ({ path: file.path, name: file.name, kind: file.kind ?? 'file', mime: file.mime ?? '' }))
  const changes: Partial<CronJobSettings> = {}
  if (schedule) changes.schedule = schedule
  if (name.value.trim() !== props.job?.name) changes.name = name.value.trim()
  if (prompt.value.trim() !== props.job?.prompt) changes.prompt = prompt.value.trim()
  if (JSON.stringify(files) !== JSON.stringify(props.job?.attachments)) changes.attachments = files
  if (taskWorkspace.value && workspaceChanged.value) changes.workspace = taskWorkspace.value
  if (Object.keys(changes).length) emit('save', changes)
  else emit('cancel')
}
</script>

<template>
  <form class="cron-editor" :class="{ 'workspace-cron-editor': workspace }" @submit.prevent="save">
    <label>{{ t('nodeCron.name') }}
      <FormTextInput v-model="name" required maxlength="120" :placeholder="t('nodeCron.namePlaceholder')" :disabled="saving" />
    </label>
    <div class="prompt-field">
      <span>{{ t('nodeCron.prompt') }}</span>
      <div class="prompt-box">
        <ExpandableTextarea v-model="prompt" :aria-label="t('nodeCron.prompt')" :placeholder="t('nodeCron.promptPlaceholder')"
          :min-height="workspace ? '142px' : '78px'" max-height="300px" :max-length="32000" inline-only :disabled="saving" @paste="pasteFiles" />
        <ul v-if="attachments.length" class="attachment-list">
          <li v-for="(file, index) in attachments" :key="file.path">
            <img v-if="isImageAttachment(file)" :src="attachmentPreviewHref(file)" alt="" />
            <span>{{ file.name }}</span>
            <ActionButton compact :disabled="saving" :aria-label="t('nodeCron.removeAttachment', { name: file.name })" @click="remove(index)">×</ActionButton>
          </li>
        </ul>
        <input ref="picker" type="file" multiple hidden @change="receiveFiles" />
        <div class="prompt-tools">
          <ScheduledTaskFolderFields v-model="taskWorkspace" :worker-id="workerId" :disabled="disabled" />
          <ActionButton compact :disabled="disabled" @click="picker?.click()">
            {{ t(isUploading ? 'nodeCron.uploading' : 'nodeCron.addAttachments') }}
          </ActionButton>
        </div>
      </div>
    </div>
    <slot name="target" />
    <div class="schedule-controls">
      <label>{{ t('nodeCron.trigger') }}
        <FormSelect v-model="timing.kind" :disabled="saving">
          <option value="daily">{{ t('nodeCron.daily') }}</option>
          <option value="at">{{ t('nodeCron.at') }}</option>
          <option value="every">{{ t('nodeCron.every') }}</option>
          <option v-if="job?.schedule.kind === 'cron' && initialTiming.kind === 'cron'" value="cron">{{ t('nodeCron.expression') }}</option>
        </FormSelect>
      </label>
      <template v-if="timing.kind === 'at'">
        <label>{{ t('nodeCron.date') }}
          <FormTextInput v-model="executionDate" type="date" required :disabled="saving" />
        </label>
        <label>{{ t('nodeCron.time') }}
          <FormTextInput v-model="executionTime" type="time" required :disabled="saving" />
        </label>
      </template>
      <label v-else-if="timing.kind === 'daily'">{{ t('nodeCron.time') }}
        <FormTextInput v-model="timing.dailyTime" type="time" required :disabled="saving" />
      </label>
      <template v-else-if="timing.kind === 'every'">
        <label>{{ t('nodeCron.interval') }}
          <FormTextInput v-model="timing.amount" type="number" required min="1" step="1" :disabled="saving" />
        </label>
        <label>{{ t('nodeCron.unit') }}
          <FormSelect v-model="timing.unit" :disabled="saving">
            <option v-for="unit in intervalUnits" :key="unit" :value="unit">{{ t(`nodeCron.unit.${unit}`) }}</option>
          </FormSelect>
        </label>
        <label class="repeat"><FormCheckbox v-model="timing.repeat" :disabled="saving" />{{ t('nodeCron.repeat') }}</label>
      </template>
      <div v-else-if="job?.schedule.kind === 'cron'" class="custom-expression">{{ job.schedule.expression }} · {{ job.schedule.timezone }}</div>
    </div>
    <p v-if="timing.kind === 'daily' || timing.kind === 'at'" class="timezone-hint">
      {{ t('nodeCron.timezone', { timezone: timing.kind === 'daily' ? timing.timezone : localTimezone }) }}
    </p>
    <div v-if="uploadError || validationError" class="error" role="alert">{{ validationError || uploadError }}</div>
    <div class="actions">
      <ActionButton compact :disabled="disabled" @click="emit('cancel')">{{ t('nodeCron.cancel') }}</ActionButton>
      <ActionButton compact variant="primary" type="submit" :disabled="disabled || !canSubmit || !folderReady || !timingReady || !name.trim() || !prompt.trim()">
        {{ t(saving ? 'common.saving' : 'nodeCron.save') }}
      </ActionButton>
    </div>
  </form>
</template>

<style scoped>
.cron-editor, .cron-editor label, .prompt-field { display: grid; gap: 5px; min-width: 0; }
.cron-editor { gap: 10px; padding: 10px 0; }
.schedule-controls { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(130px, 100%), 1fr)); gap: 8px; }
.workspace-cron-editor { padding: 0; gap: 14px; font-size: var(--desktop-body-size); }
.workspace-cron-editor .schedule-controls { gap: 12px; }
.prompt-box { min-width: 0; display: grid; gap: 6px; justify-items: start; }
.workspace-cron-editor .prompt-box {
  padding: 8px; border: 1px solid var(--border-subtle); border-radius: 16px; background: var(--bg-primary);
}
.workspace-cron-editor .prompt-box :deep(.expandable-textarea__input) {
  border-color: transparent; background: transparent; color: var(--text-primary);
  font-size: var(--desktop-body-size);
}
.workspace-cron-editor .prompt-box :deep(.expandable-textarea__input::placeholder) {
  color: var(--chat-muted, var(--text-tertiary));
  font-size: var(--desktop-caption-size);
  opacity: 1;
}
.workspace-cron-editor .prompt-box :deep(.expandable-textarea__input:focus-visible) { border-color: var(--form-control-focus, var(--ui-control-focus)); }
.prompt-tools { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; width: 100%; min-width: 0; }
.workspace-cron-editor .prompt-tools { padding-inline: 3px; }
.cron-editor .repeat { grid-column: 1 / -1; display: flex; align-items: center; }
.actions { display: flex; flex-wrap: wrap; gap: 6px; }
.workspace-cron-editor .actions { justify-content: flex-end; gap: 8px; }
.custom-expression { align-self: end; }
.timezone-hint { color: var(--text-secondary); font-size: 12px; margin: 0; }
.attachment-list { display: grid; gap: 5px; list-style: none; padding: 0; margin: 0; }
.attachment-list li { display: flex; gap: 8px; align-items: center; }
.attachment-list span { flex: 1; overflow-wrap: anywhere; }
.attachment-list img { width: 32px; height: 32px; object-fit: cover; border-radius: 4px; }
.error { color: var(--ui-danger-text, #f87171); overflow-wrap: anywhere; }
</style>
