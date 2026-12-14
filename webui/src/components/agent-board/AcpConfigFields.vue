<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { discoverAcp, listAcpTargets, type AcpConfig, type AcpField, type AcpTargetOption } from '../../harnessApi'
import FormCheckbox from '../FormCheckbox.vue'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'

const props = defineProps<{ value: AcpConfig }>()
const emit = defineEmits<{ change: [value: AcpConfig]; ready: [value: boolean] }>()
const fields = ref<AcpField[]>([]), error = ref(''), busy = ref(false)
const targets = ref<AcpTargetOption[]>([]), targetsBusy = ref(true), targetsError = ref('')
type Operation = { config: AcpConfig; change?: [string, string | boolean]; save?: 'selection' | 'defaults' }
const attemptedTarget = ref(props.value.target)
const readyTargets = computed(() => targets.value.filter(t => t.status === 'ready'))
const unavailableTargets = computed(() => targets.value.filter(t => t.status !== 'ready'))
const selectedTarget = computed(() => targets.value.find(t => t.value === attemptedTarget.value))
let lastOperation: Operation
let sequence = 0, expectedEcho: string | undefined
let disposed = false

async function load(op: Operation) {
  const seq = ++sequence
  lastOperation = op
  attemptedTarget.value = op.config.target
  expectedEcho = undefined
  busy.value = true
  error.value = ''
  emit('ready', false)
  try {
    const result = await discoverAcp(op.config, op.change)
    if (seq !== sequence) return
    fields.value = result.fields
    if (op.save) {
      const next = { target: op.config.target, selections: op.save === 'defaults' ? {} :
        Object.fromEntries(result.fields.map(f => [f.id, f.current])) }
      expectedEcho = JSON.stringify(next)
      emit('change', next)
    }
    emit('ready', true)
  } catch (e) {
    if (seq !== sequence) return
    fields.value = []
    error.value = String(e)
  } finally {
    if (seq === sequence) busy.value = false
  }
}
function defaults(target: string) {
  if (!readyTargets.value.some(t => t.value === target)) return
  fields.value = []
  return load({ config: { target, selections: {} }, save: 'defaults' })
}

function syncSavedConfig() {
  sequence++
  expectedEcho = undefined
  attemptedTarget.value = props.value.target
  fields.value = []
  busy.value = false
  error.value = ''
  if (!targetsBusy.value && readyTargets.value.some(t => t.value === props.value.target)) {
    void load({ config: props.value })
  } else {
    emit('ready', false)
  }
}

async function refreshTargets() {
  targetsBusy.value = true
  targetsError.value = ''
  targets.value = []
  syncSavedConfig()
  try {
    const result = await listAcpTargets()
    if (!disposed) targets.value = result.targets
  } catch (e) {
    if (!disposed) targetsError.value = String(e)
  } finally {
    if (!disposed) {
      targetsBusy.value = false
      syncSavedConfig()
    }
  }
}

watch(() => JSON.stringify(props.value), key => {
  if (key === expectedEcho) { expectedEcho = undefined; return }
  syncSavedConfig()
})
onMounted(refreshTargets)
onBeforeUnmount(() => { disposed = true; sequence++; emit('ready', true) })
</script>
<template>
  <div class="acp-fields" :aria-busy="targetsBusy || busy">
    <label>目标 Agent / Target
      <FormSelect :model-value="attemptedTarget" :disabled="targetsBusy || busy || !readyTargets.length" @change="defaults($event)">
        <option value="" disabled>请选择已安装的 Agent</option>
        <option v-if="attemptedTarget && !selectedTarget" :value="attemptedTarget" disabled>{{ attemptedTarget }}</option>
        <option v-for="t in targets" :key="t.value" :value="t.value" :disabled="t.status !== 'ready'">{{ t.label }}</option>
      </FormSelect>
    </label>
    <div class="acp-target-status">
      <small v-if="targetsBusy" role="status">正在检测已安装的 ACP Agent…</small>
      <small v-else-if="targetsError" role="alert">无法读取 ACP Agent 列表：{{ targetsError }}</small>
      <template v-else>
        <small v-if="attemptedTarget && !selectedTarget" role="status">已保存的目标 {{ attemptedTarget }} 当前不可用。</small>
        <small v-if="!readyTargets.length" role="status">没有可用的 ACP Agent。使用 Codex 时，请到「设置 → Model Provider → OpenAI Codex」安装 Codex ACP adapter，再刷新列表。其他目标请在对应的 Model Provider 账户或 Harness 中安装。</small>
        <small v-for="t in unavailableTargets" :key="t.value" role="status">
          {{ t.label }}：{{ t.status === 'busy' ? '安装状态正在变更，请稍后刷新。' : `检测失败：${t.error}` }}
        </small>
      </template>
      <button type="button" :disabled="targetsBusy || busy" @click="refreshTargets">刷新已安装列表</button>
    </div>
    <label v-for="f in fields" :key="f.id">{{ f.label }}
      <FormCheckbox
        v-if="f.type === 'boolean'"
        :model-value="Boolean(f.current)"
        :disabled="busy"
        @update:model-value="load({config: value, change: [f.id, $event], save: 'selection'})"
      />
      <FormTextInput
        v-else-if="f.type === 'text'"
        :model-value="String(f.current ?? '')"
        :disabled="busy"
        @change="load({config: value, change: [f.id, $event], save: 'selection'})"
      />
      <FormSelect v-else :model-value="String(f.current ?? '')" :disabled="busy" @change="load({config: value, change: [f.id, $event], save: 'selection'})">
        <option v-for="o in f.options ?? []" :key="o.value" :value="o.value">{{ o.label }}</option>
      </FormSelect>
    </label>
    <small v-if="busy" role="status">正在读取 Agent 选项…</small>
    <div v-if="error" role="alert">{{ error }}
      <button type="button" :disabled="busy" @click="load(lastOperation)">重试</button>
      <button type="button" :disabled="busy" @click="defaults(attemptedTarget)">使用运行时默认值</button>
    </div>
  </div>
</template>
<style scoped>
.acp-fields, .acp-fields label, .acp-target-status { display: grid; gap: .35rem; }
.acp-fields { gap: .65rem; }
.acp-target-status button { justify-self: start; }
</style>
