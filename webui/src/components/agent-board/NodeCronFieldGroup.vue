<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { t, useI18n } from '../../i18n'
import { createNodeCronJob, deleteNodeCronJob, listNodeCronJobs, updateNodeCronJob,
  type CronJob, type CronJobSettings, type NodeCronJobs } from '../../nodeCronApi'
import ActionButton from '../ActionButton.vue'
import DangerButton from '../DangerButton.vue'
import NodeCronEditor from './NodeCronEditor.vue'
import { cronTimingDraft } from './cronScheduleEditor'

const props = withDefaults(defineProps<{
  graphId: string; nodeId: string; workerId: string | null; expanded?: boolean; listOnly?: boolean
}>(), { expanded: false, listOnly: false })
const emit = defineEmits<{ busy: [value: boolean]; editing: [value: boolean] }>()
const { locale } = useI18n()
const data = ref<NodeCronJobs | null>(null)
const editing = ref<CronJob | null | undefined>(undefined)
const busy = ref(false)
const error = ref('')
const target = () => ({ graphId: props.graphId, nodeId: props.nodeId })
let disposed = false
onBeforeUnmount(() => { disposed = true })
onMounted(() => { if (props.expanded) void perform(refresh) })
watch(busy, value => { if (!disposed) emit('busy', value) })
watch(() => editing.value !== undefined, value => { if (!disposed) emit('editing', value) })

const latestRuns = computed(() => {
  const runs = new Map<string, NodeCronJobs['recent_runs'][number]>()
  for (const run of data.value?.recent_runs ?? []) if (!runs.has(run.job_id)) runs.set(run.job_id, run)
  return runs
})

function formatTime(timestamp: number) {
  return new Intl.DateTimeFormat(locale.value, { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(timestamp * 1000))
}

function describe(job: CronJob) {
  const schedule = job.schedule
  if (schedule.kind === 'at') return formatTime(Date.parse(schedule.at) / 1000)
  if (schedule.kind === 'cron') {
    const timing = cronTimingDraft(schedule)
    if (timing.kind === 'daily') return t('nodeCron.dailySummary', { time: timing.dailyTime, timezone: timing.timezone })
    return `${schedule.expression} · ${schedule.timezone}`
  }
  const { amount, unit } = cronTimingDraft(schedule)
  return t(schedule.repeat ? 'nodeCron.everySummary' : 'nodeCron.onceSummary', { amount, unit: t(`nodeCron.unit.${unit}`) })
}

function canResume(job: CronJob) {
  return job.schedule.kind !== 'at' || Date.parse(job.schedule.at) > Date.now()
}

async function refresh() {
  data.value = await listNodeCronJobs(target())
}

async function perform(action: () => Promise<unknown>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    await action()
  } catch (failure) {
    if (!disposed) error.value = failure instanceof Error ? failure.message : String(failure)
  } finally {
    busy.value = false
  }
}

function onToggle(event: Event) {
  if ((event.currentTarget as HTMLDetailsElement).open && editing.value === undefined) void perform(refresh)
}

function save(changes: Partial<CronJobSettings>) {
  void perform(async () => {
    const job = editing.value
    if (job) {
      const keepScheduled = changes.schedule && (job.enabled || job.next_run === null)
      await updateNodeCronJob(target(), job, { ...changes, ...(keepScheduled ? { enabled: true } : {}) })
    } else if (changes.name && changes.prompt && changes.schedule && changes.attachments && changes.workspace) {
      await createNodeCronJob(target(), { name: changes.name, prompt: changes.prompt, schedule: changes.schedule,
        attachments: changes.attachments, workspace: changes.workspace })
    } else {
      throw new Error(t('nodeCron.incomplete'))
    }
    editing.value = undefined
    await refresh()
  })
}

function setEnabled(job: CronJob) {
  void perform(async () => {
    await updateNodeCronJob(target(), job, { enabled: !job.enabled })
    await refresh()
  })
}

function removeJob(job: CronJob) {
  if (!window.confirm(t('nodeCron.confirmDelete', { name: job.name }))) return
  void perform(async () => {
    await deleteNodeCronJob(target(), job)
    await refresh()
  })
}
</script>

<template>
  <component :is="expanded ? 'section' : 'details'" class="node-cron config-field-group" @toggle="onToggle">
    <summary v-if="!expanded" class="config-field-group-summary">{{ t('nodeCron.title') }}</summary>
    <div class="node-cron-content">
      <div class="hint">{{ t('nodeCron.hint') }}</div>
      <div v-if="error" class="error" role="alert">{{ appErrorMessage(error) }}</div>
      <NodeCronEditor v-if="editing !== undefined" :job="editing" :saving="busy" :worker-id="workerId" @save="save" @cancel="editing = undefined" />
      <template v-else>
        <div class="actions">
          <ActionButton v-if="!listOnly" compact variant="primary" :disabled="busy || !data" @click="editing = null">{{ t('nodeCron.add') }}</ActionButton>
          <ActionButton compact :disabled="busy" @click="perform(refresh)">{{ t('nodeCron.refresh') }}</ActionButton>
        </div>
        <div v-if="busy && !data" role="status">{{ t('nodeCron.loading') }}</div>
        <div v-else-if="data && !data.jobs.length" class="hint">{{ t('nodeCron.empty') }}</div>
        <article v-for="job in data?.jobs ?? []" :key="job.id" class="job">
          <strong>{{ job.name }}</strong>
          <div class="hint" :title="job.workspace?.path">{{ job.workspace?.path || t('nodeCron.inheritedFolder') }}</div>
          <div>{{ describe(job) }} · {{ t(job.enabled ? 'nodeCron.enabled' : job.next_run === null ? 'nodeCron.inactive' : 'nodeCron.paused') }}</div>
          <div v-if="job.enabled && job.next_run !== null">{{ t('nodeCron.next', { time: formatTime(job.next_run) }) }}</div>
          <template v-if="latestRuns.get(job.id)">
            <div>{{ t('nodeCron.latest', { status: t(`nodeCron.status.${latestRuns.get(job.id)?.status}`), time: formatTime(latestRuns.get(job.id)!.scheduled_at) }) }}</div>
            <div v-if="latestRuns.get(job.id)?.error" class="error">{{ appErrorMessage(latestRuns.get(job.id)?.error) }}</div>
          </template>
          <div class="actions">
            <ActionButton compact :disabled="busy" @click="editing = job">{{ t('nodeCron.edit') }}</ActionButton>
            <ActionButton v-if="job.enabled || canResume(job)" compact :disabled="busy" @click="setEnabled(job)">
              {{ t(job.enabled ? 'nodeCron.pause' : job.next_run === null ? 'nodeCron.reschedule' : 'nodeCron.resume') }}
            </ActionButton>
            <DangerButton compact :disabled="busy" @click="removeJob(job)">{{ t('nodeCron.delete') }}</DangerButton>
          </div>
        </article>
      </template>
    </div>
  </component>
</template>

<style scoped>
.node-cron { flex: 0 0 auto; }
.node-cron-content, .job { display: grid; gap: 8px; min-width: 0; overflow-wrap: anywhere; }
.node-cron-content { padding: 12px; font-size: var(--desktop-control-size, 13px); }
.job { border-top: 1px solid var(--ui-control-border, rgba(148, 163, 184, 0.28)); padding-top: 8px; }
.hint { color: var(--theme-panel-node-side-editor-text-secondary, inherit); }
.actions { display: flex; flex-wrap: wrap; gap: 6px; }
.error { color: var(--ui-danger-text, #f87171); }
</style>
