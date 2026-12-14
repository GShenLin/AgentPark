<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { t } from '../i18n'
import ActionButton from './ActionButton.vue'
import FormSelect from './FormSelect.vue'
import FormTextInput from './FormTextInput.vue'
import FormCheckbox from './FormCheckbox.vue'
import KnowledgeLibraryForm from './settings/KnowledgeLibraryForm.vue'
import KnowledgeSourceDialog from './KnowledgeSourceDialog.vue'
import KnowledgeTurnPreview from './KnowledgeTurnPreview.vue'
import { previewDeposit, saveDeposit, selectedDepositTurns, type DepositPreview, type DepositResult, type DepositScope } from '../knowledgeDepositApi'
import type { KnowledgeLibrary } from '../knowledgeApi'

const props = defineProps<{ graphId: string; nodeId: string }>()
const emit = defineEmits<{ close: []; saved: [] }>()
const preview = ref<DepositPreview | null>(null), library = ref(''), loading = ref(false), saving = ref(false)
const error = ref(''), title = ref(`${props.nodeId} · 对话原文`), scope = ref<DepositScope>('all')
const selected = ref<string[]>([]), since = ref(''), until = ref(''), attach = ref(true)
const creating = ref(false), result = ref<DepositResult | null>(null), sourceId = ref(''), previewTurn = ref('')
const filter = ref('')
let generation = 0
const busy = computed(() => loading.value || saving.value)
const libraries = computed(() => (preview.value?.libraries || []).filter(item => item.name.toLowerCase().includes(filter.value.toLowerCase())))
const mounted = computed(() => libraries.value.filter(item => item.mounted_from.length))
const other = computed(() => libraries.value.filter(item => !item.mounted_from.length))
const target = computed(() => preview.value?.libraries.find(item => item.id === library.value))
const range = computed(() => selectedDepositTurns(preview.value, scope.value, selected.value, since.value, until.value))
const newCount = computed(() => range.value.reduce((sum, turn) => sum + turn.new_messages, 0))
const scopeLabels: Record<string, string> = { node: '智能体挂载', group: 'Group 继承', graph: 'Graph 继承' }
const availableTurns = computed(() => [...(preview.value?.turns || [])].reverse())

async function load() {
  const current = ++generation
  loading.value = true; error.value = ''; previewTurn.value = ''
  try {
    const value = await previewDeposit(props.graphId, props.nodeId, library.value)
    if (current !== generation) return
    preview.value = value
    if (!library.value && value.libraries.length) {
      library.value = value.libraries[0]!.id
      return
    }
    selected.value = selected.value.filter(id => value.turns.some(turn => turn.id === id))
  } catch (e) { if (current === generation) error.value = e instanceof Error ? e.message : String(e) }
  finally { if (current === generation) loading.value = false }
}
watch(library, () => { result.value = null; sourceId.value = ''; void load() })
onMounted(load)
onBeforeUnmount(() => { generation++ })
function toggle(id: string) { selected.value = selected.value.includes(id) ? selected.value.filter(value => value !== id) : [...selected.value, id] }
function created(value: KnowledgeLibrary) { creating.value = false; library.value = value.id }
async function save() {
  if (!preview.value || busy.value || !library.value || !newCount.value) return
  saving.value = true; error.value = ''; result.value = null
  try {
    result.value = await saveDeposit(props.graphId, props.nodeId, {
      library_id: library.value, epoch: preview.value.epoch, revision: preview.value.revision,
      title: title.value, scope: scope.value, turn_ids: selected.value,
      ...(scope.value === 'time' ? { since: new Date(since.value).toISOString(), until: new Date(until.value).toISOString() } : {}),
      attach: !!preview.value.can_attach && attach.value && !target.value?.mounted_from.length,
    })
    emit('saved')
    await load()
  } catch (e) { error.value = e instanceof Error ? e.message : String(e) }
  finally { saving.value = false }
}
</script>

<template>
  <Teleport to="body"><div class="knowledge-dialog-overlay" @keydown.esc.stop="!busy && emit('close')">
    <section class="knowledge-dialog" role="dialog" aria-modal="true" aria-label="沉淀聊天到知识库">
      <header><h2>沉淀聊天到知识库</h2><ActionButton :disabled="busy" @click="emit('close')">关闭</ActionButton></header>
      <p>来源：{{ graphId }} / {{ nodeId }}。保存对话原文与出处，不进行 AI 整理。附件保留引用，不复制附件文件。</p>
      <p>已沉淀到目标库的消息会自动跳过；清空智能体记忆会重置沉淀标记，知识库里的原文仍保留。</p>
      <p v-if="error" class="knowledge-dialog-error" role="alert">{{ error }}</p>
      <div class="knowledge-dialog-actions"><FormTextInput v-model="filter" placeholder="搜索知识库" aria-label="搜索知识库" />
        <ActionButton :disabled="busy" @click="creating = !creating">{{ creating ? '取消新建' : '新建知识库' }}</ActionButton></div>
      <KnowledgeLibraryForm v-if="creating" :library="null" application-only @saved="created" @cancel="creating = false" />
      <label>目标知识库<FormSelect v-model="library" :disabled="busy || creating">
        <option value="" disabled>请选择已有知识库，或新建一个</option>
        <optgroup v-if="mounted.length" label="当前智能体可用">
          <option v-for="item in mounted" :key="item.id" :value="item.id">{{ item.name }} · {{ item.mounted_from.map(value => scopeLabels[value]).join(' / ') }}</option>
        </optgroup>
        <optgroup v-if="other.length" label="其他知识库"><option v-for="item in other" :key="item.id" :value="item.id">{{ item.name }}</option></optgroup>
      </FormSelect></label>
      <p v-if="target">{{ target.allow_mcp ? '此库允许 MCP 读取，保存的聊天将随该知识库提供给有权使用它的客户端。' : '此库未开放 MCP 读取。' }}</p>
      <p v-if="target?.index_configured === false">{{ t('knowledge.configurationHint') }}</p>
      <label v-if="preview?.can_attach && target && !target.mounted_from.length" class="knowledge-dialog-check"><FormCheckbox v-model="attach" :disabled="busy" />同时挂载到当前智能体</label>
      <label>资料标题<FormTextInput v-model="title" :disabled="busy" maxlength="240" /></label>
      <label>聊天范围<FormSelect v-model="scope" :disabled="busy">
        <option value="all">全部历史中的未沉淀内容</option><option value="latest">最近一轮完整对话</option>
        <option value="selected">选择若干轮对话</option><option value="time">指定时间范围</option>
      </FormSelect></label>
      <div v-if="scope === 'time'" class="knowledge-dialog-actions">
        <label>开始时间<FormTextInput v-model="since" type="datetime-local" :disabled="busy" /></label>
        <label>结束时间<FormTextInput v-model="until" type="datetime-local" :disabled="busy" /></label>
      </div>
      <p v-if="loading" role="status">正在加载聊天与沉淀标记…</p>
      <p v-else>本记忆批次已向此库沉淀 {{ preview?.marked_messages || 0 }} 条消息；当前范围 {{ range.length }} 轮，将新增 {{ newCount }} 条消息。生成中或尚无完整回答的对话暂不沉淀。</p>
      <div class="knowledge-dialog-turns">
        <article v-for="turn in availableTurns" :key="turn.id" class="knowledge-dialog-turn">
          <label class="knowledge-dialog-check"><FormCheckbox v-if="scope === 'selected'" :model-value="selected.includes(turn.id)"
            :disabled="busy || !turn.complete || !turn.new_messages" @update:model-value="toggle(turn.id)" />
            {{ turn.created_at }} · {{ !turn.complete ? '尚未完成' : !turn.new_messages ? '已沉淀' : `未沉淀 ${turn.new_messages} 条` }}</label>
          <p>{{ turn.text }}</p>
          <div class="knowledge-dialog-actions"><ActionButton compact @click="previewTurn = previewTurn === turn.id ? '' : turn.id">预览原文</ActionButton>
            <ActionButton v-for="entry in turn.entries" :key="entry" compact @click="sourceId = entry">查看已沉淀原文</ActionButton></div>
          <KnowledgeTurnPreview v-if="previewTurn === turn.id" :graph-id="graphId" :node-id="nodeId" :turn-id="turn.id" />
        </article>
        <p v-if="preview && !preview.turns.length">智能体尚无可沉淀的聊天记录。</p>
      </div>
      <p v-if="result" role="status">{{ t('knowledge.depositResult', { saved: result.saved_messages, skipped: result.skipped_messages }) }} {{ t(result.pending_index ? 'knowledge.pendingHint' : 'knowledge.indexStatusHint') }}</p>
      <div v-if="result?.entry_ids.length" class="knowledge-dialog-actions"><ActionButton v-for="entry in result.entry_ids" :key="entry" @click="sourceId = entry">查看沉淀原文</ActionButton></div>
      <footer><ActionButton :disabled="busy" @click="load">刷新范围与标记</ActionButton>
        <ActionButton variant="primary" :disabled="busy || creating || !library || !title.trim() || !newCount || !!error" @click="save">{{ saving ? '正在保存…' : '保存并建立索引' }}</ActionButton></footer>
    </section>
  </div></Teleport>
  <KnowledgeSourceDialog v-if="sourceId" :library-id="library" :entry-id="sourceId" @close="sourceId = ''" />
</template>
<style scoped src="./knowledgeDialog.css"></style>
