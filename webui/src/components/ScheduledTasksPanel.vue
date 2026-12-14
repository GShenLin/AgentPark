<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { listNodeInstanceConfigs, type GraphInfo, type NodeInstanceConfig } from '../api'
import { t } from '../i18n'
import { createNodeCronJob, cronWorkerId, type CronJobSettings } from '../nodeCronApi'
import ActionButton from './ActionButton.vue'
import ScheduledTaskTargetFields from './ScheduledTaskTargetFields.vue'
import NodeCronEditor from './agent-board/NodeCronEditor.vue'
import NodeCronFieldGroup from './agent-board/NodeCronFieldGroup.vue'

const props = defineProps<{ projects: GraphInfo[]; currentProjectId: string | null; currentNodeId: string | null; backLabel?: string }>()
const emit = defineEmits<{ close: [] }>()
const graphId = ref(props.currentProjectId || props.projects[0]?.id || '')
const nodeId = ref('')
const nodes = ref<NodeInstanceConfig[]>([])
const loading = ref(false)
const error = ref('')
const view = ref<'create' | 'list'>('create')
const formDirty = ref(false)
const uploading = ref(false)
const taskSaving = ref(false)
const scheduleBusy = ref(false)
const scheduleEditing = ref(false)
const selected = computed(() => nodes.value.find(node => node.node_id === nodeId.value))
const workerId = computed(() => cronWorkerId(selected.value))
const busy = computed(() => scheduleBusy.value || taskSaving.value || uploading.value)
const editingLocked = computed(() => busy.value || scheduleEditing.value)
const canSubmit = computed(() => workerId.value !== null && !loading.value && !busy.value)
const targetFields = computed(() => ({
  projects: props.projects, nodes: nodes.value, loading: loading.value, locked: editingLocked.value,
  error: error.value,
}))

watch(graphId, async (id, _, onCleanup) => {
  let active = true
  onCleanup(() => { active = false })
  nodes.value = []
  nodeId.value = ''
  error.value = ''
  loading.value = !!id
  if (!id) return
  try {
    const data = await listNodeInstanceConfigs(id)
    if (!active) return
    nodes.value = data.nodes.filter(node => node.type_id === 'agent_node')
    const current = id === props.currentProjectId && nodes.value.find(node => node.node_id === props.currentNodeId)
    nodeId.value = (current || (nodes.value.length === 1 ? nodes.value[0] : undefined))?.node_id || ''
  } catch (cause) {
    if (active) error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    if (active) loading.value = false
  }
}, { immediate: true })

function requestBack() {
  if (confirmLeave()) emit('close')
}

function confirmLeave() {
  return !busy.value && (!(scheduleEditing.value || formDirty.value) || window.confirm(t('settings.unsavedConfirm')))
}

function switchView(next: 'create' | 'list') {
  if (!confirmLeave()) return
  view.value = next
  formDirty.value = false
  scheduleEditing.value = false
  error.value = ''
}

async function saveTask(changes: Partial<CronJobSettings>) {
  if (!canSubmit.value || !changes.name || !changes.prompt || !changes.schedule || !changes.attachments || !changes.workspace) return
  taskSaving.value = true
  error.value = ''
  try {
    await createNodeCronJob({ graphId: graphId.value, nodeId: nodeId.value }, {
      name: changes.name, prompt: changes.prompt, schedule: changes.schedule, attachments: changes.attachments,
      workspace: changes.workspace,
    })
    formDirty.value = false
    view.value = 'list'
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    taskSaving.value = false
  }
}

defineExpose({ requestBack, confirmLeave })
</script>

<template>
  <section class="scheduled-panel" :aria-label="t('nodeCron.title')">
    <header class="scheduled-head">
      <h1>{{ t('nodeCron.title') }}</h1>
      <div class="scheduled-tools">
        <ActionButton compact :disabled="busy" @click="switchView(view === 'create' ? 'list' : 'create')">
          {{ t(view === 'create' ? 'nodeCron.taskList' : 'nodeCron.newTask') }}
        </ActionButton>
        <ActionButton compact :disabled="busy" @click="requestBack">{{ backLabel ?? t('common.close') }}</ActionButton>
      </div>
    </header>
    <div class="scheduled-body">
      <NodeCronEditor v-if="view === 'create'" workspace :job="null" :saving="taskSaving" :can-submit="canSubmit" :worker-id="workerId"
        @save="saveTask" @cancel="requestBack" @dirty="formDirty = $event" @uploading="uploading = $event">
        <template #target>
          <ScheduledTaskTargetFields v-bind="targetFields" v-model:graph-id="graphId" v-model:node-id="nodeId" />
        </template>
      </NodeCronEditor>
      <template v-else>
        <ScheduledTaskTargetFields v-bind="targetFields" v-model:graph-id="graphId" v-model:node-id="nodeId" />
        <NodeCronFieldGroup v-if="selected" :key="JSON.stringify([graphId, nodeId])" :graph-id="graphId" :node-id="nodeId"
          :worker-id="workerId" expanded list-only
          @busy="scheduleBusy = $event" @editing="scheduleEditing = $event" />
      </template>
    </div>
  </section>
</template>

<style scoped>
.scheduled-panel { flex: 1; display: flex; flex-direction: column; min-height: 0; min-width: 0; background: var(--bg-primary); }
.scheduled-head {
  display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
  flex-shrink: 0; padding: 16px clamp(16px, 2vw, 22px); border-bottom: 1px solid var(--border-subtle); background: var(--desktop-chrome);
}
.scheduled-head h1 { margin: 0; font-size: var(--desktop-title-size); font-weight: var(--desktop-title-weight); }
.scheduled-tools { display: flex; gap: 6px; }
.scheduled-body { flex: 1; display: grid; align-content: start; gap: 16px; min-height: 0; overflow: auto; padding: 18px clamp(16px, 3vw, 28px); }
</style>
