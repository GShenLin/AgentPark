<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { listGraphs, listNodeInstanceConfigs, type GraphInfo, type NodeInstanceConfig, type RuntimeEventRule } from '../../api'
import { t } from '../../i18n'
import { supportsNodeSessions } from '../../nodeSessionSupport'
import ActionButton from '../ActionButton.vue'
import FormCheckbox from '../FormCheckbox.vue'
import FormSelect from '../FormSelect.vue'

const props = defineProps<{ graphId: string; nodeId: string; event: string; rule: RuntimeEventRule; disabled: boolean }>()
const emit = defineEmits<{ save: [patch: Partial<RuntimeEventRule>] }>()

const graph = ref('')
const target = ref('')
const mode = ref<'message' | 'drafts'>('message')
const text = ref('')
const include = ref(false)
const graphs = ref<GraphInfo[]>([])
const nodes = ref<NodeInstanceConfig[]>([])
const loading = ref(false)
const error = ref('')
const refresh = ref(0)
const canInclude = computed(() => props.event === 'WorkPersisted')
const choices = computed(() => nodes.value.filter(node => (graph.value !== props.graphId || node.node_id !== props.nodeId)
  && (mode.value !== 'drafts' || supportsNodeSessions(node.type_id))))

function savedRuleSignature(rule: RuntimeEventRule) {
  const savedMode = rule.params?.mode === 'drafts' ? 'drafts' : 'message'
  return JSON.stringify([
    rule.params?.graph_id || props.graphId,
    rule.target || '',
    savedMode,
    savedMode === 'message' ? (rule.params?.message || '') : '',
    savedMode === 'message' && rule.params?.include_persisted === true,
  ])
}

watch(() => savedRuleSignature(props.rule), () => {
  const rule = props.rule
  graph.value = rule.params?.graph_id || props.graphId
  target.value = rule.target
  mode.value = rule.params?.mode || 'message'
  text.value = rule.params?.message || ''
  include.value = rule.params?.include_persisted === true
}, { immediate: true })

watch([graph, refresh], async ([id], _, onCleanup) => {
  let current = true
  onCleanup(() => { current = false })
  nodes.value = []
  loading.value = true
  error.value = ''
  try {
    const [available, result] = await Promise.all([listGraphs(), listNodeInstanceConfigs(id, 0, 'board')])
    if (!current) return
    graphs.value = available
    nodes.value = result.nodes
  } catch (cause) {
    if (current) error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    if (current) loading.value = false
  }
}, { immediate: true })

const valid = computed(() => choices.value.some(node => node.node_id === target.value)
  && (mode.value === 'drafts' || !!text.value.trim() || canInclude.value && include.value))
const needsInitialSave = computed(() => !props.rule.target)
const dirty = computed(() => {
  const savedMode = props.rule.params?.mode === 'drafts' ? 'drafts' : 'message'
  if (graph.value !== (props.rule.params?.graph_id || props.graphId)) return true
  if (target.value !== (props.rule.target || '')) return true
  if (mode.value !== savedMode) return true
  if (mode.value === 'message') {
    if (text.value !== (props.rule.params?.message || '')) return true
    if ((canInclude.value && include.value) !== (props.rule.params?.include_persisted === true)) return true
  }
  return false
})
const canSave = computed(() => !props.disabled && !loading.value && valid.value && (dirty.value || needsInitialSave.value))

function save() {
  if (!canSave.value) return
  emit('save', {
    target: target.value,
    params: mode.value === 'drafts' ? { graph_id: graph.value, mode: 'drafts' } : {
      graph_id: graph.value, mode: 'message', message: text.value, include_persisted: canInclude.value && include.value,
    },
    enabled: props.rule.enabled !== false || !props.rule.target,
  })
}
</script>

<template>
  <div class="delivery-fields">
    <FormSelect :model-value="graph" compact :disabled="disabled" :aria-label="t('nodeUi.nodeSendGraph')"
      @change="graph = $event; target = ''">
      <option v-if="!graphs.some(item => item.id === graph)" :value="graph">{{ graph }}</option>
      <option v-for="item in graphs" :key="item.id" :value="item.id">{{ item.name || item.id }}</option>
    </FormSelect>
    <FormSelect :model-value="mode" compact :disabled="disabled" :aria-label="t('nodeUi.nodeSendMode')"
      @change="mode = $event === 'drafts' ? 'drafts' : 'message'">
      <option value="message">{{ t('nodeUi.nodeSendMessage') }}</option>
      <option value="drafts">{{ t('nodeUi.nodeSendDrafts') }}</option>
    </FormSelect>
    <FormSelect v-model="target" compact :disabled="disabled || loading" :aria-label="t('nodeUi.nodeSendTarget')">
      <option value="" disabled>{{ loading ? t('nodeUi.loading') : t('nodeUi.nodeSendTarget') }}</option>
      <option v-if="target && !choices.some(node => node.node_id === target)" :value="target" disabled>{{ target }}</option>
      <option v-for="node in choices" :key="node.node_id" :value="node.node_id">{{ node.DisplayName || node.node_id }}</option>
    </FormSelect>
    <template v-if="mode === 'message'">
      <textarea v-model="text" :disabled="disabled" rows="3" :aria-label="t('nodeUi.nodeSendMessage')"
        :placeholder="t(canInclude ? 'nodeUi.nodeSendMessageHelp' : 'nodeUi.nodeSendMessage')" />
      <label v-if="canInclude">
        <FormCheckbox v-model="include" :disabled="disabled" /> {{ t('nodeUi.nodeSendInclude') }}
      </label>
    </template>
    <small v-else>{{ t('nodeUi.nodeSendDraftsHelp') }}</small>
    <small v-if="error" role="alert">{{ error }} <ActionButton compact @click="refresh++">{{ t('nodeUi.refresh') }}</ActionButton></small>
    <ActionButton compact :variant="canSave ? 'primary' : 'default'" :disabled="!canSave" @click="save">{{ t(needsInitialSave ? 'nodeUi.nodeSendSaveAndEnable' : 'nodeUi.nodeSendSave') }}</ActionButton>
  </div>
</template>

<style scoped>
.delivery-fields { display: grid; gap: 6px; min-width: 0; }
.delivery-fields textarea { width: 100%; box-sizing: border-box; resize: vertical; padding: 7px; border-radius: 8px;
  border: 1px solid var(--form-control-border); color: var(--form-control-text); background: var(--form-control-background); font: inherit; }
.delivery-fields label { display: flex; gap: 6px; align-items: center; font-size: 12px; }
.delivery-fields small { color: var(--event-muted); }
</style>
