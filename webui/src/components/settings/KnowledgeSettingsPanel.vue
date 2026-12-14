<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import FormTextInput from '../FormTextInput.vue'
import FormSelect from '../FormSelect.vue'
import KnowledgeLibraryForm from './KnowledgeLibraryForm.vue'
import KnowledgeMergeForm from './KnowledgeMergeForm.vue'
import KnowledgeApplicationSources from './KnowledgeApplicationSources.vue'
import KnowledgeSourceDialog from '../KnowledgeSourceDialog.vue'
import {
  deleteKnowledge, knowledgeCitation, listKnowledge, listKnowledgeDocuments, operateKnowledge, renameKnowledge, searchKnowledge, testKnowledge, setDefaultKnowledgeIndex,
  type KnowledgeAction, type KnowledgeDocument, type KnowledgeLibrary, type KnowledgeSearch,
} from '../../knowledgeApi'

const libraries = ref<KnowledgeLibrary[]>([])
const editor = ref<{ kind: 'create' } | { kind: 'config'; library: KnowledgeLibrary } | { kind: 'rename'; id: string } | null>(null)
const draftName = ref('')
const renameError = ref('')
const showMerge = ref(false)
const selected = ref('')
const documents = ref<KnowledgeDocument[]>([])
const cursor = ref<number | null>(null)
const stateFilter = ref('')
const query = ref('')
const mode = ref('hybrid')
const selectedLibrary = computed(() => libraries.value.find(item => item.id === selected.value))
const keywordOnly = computed(() => selectedLibrary.value?.index_configured === false)
const searchMode = computed({
  get: () => keywordOnly.value ? 'keyword' : mode.value,
  set: (value: string) => { mode.value = value },
})
const results = ref<KnowledgeSearch | null>(null)
const inspectError = ref('')
const busy = ref(false)
const error = ref('')
const message = ref('')
const sourceId = ref('')
let timer: ReturnType<typeof setTimeout> | undefined
let disposed = false
let refreshRevision = 0
const labels: Record<string, string> = {
  empty: '空库 · 首次入库后建立索引',
  deleting: '待完成删除',
  idle: '尚未开始', queued: '排队中', running: '处理中', stopping: '正在暂停', paused: '已暂停',
  failed: '任务失败', completed: '已完成', completed_with_errors: '已完成，部分文件失败',
  scan: '扫描目录', prune: '清理已删除文件', parse: '提取与分块', embedding: '向量化', pipeline: '解析 / 向量化并行处理',
  ready: '可检索', pending: '待处理', parsing: '解析中', error: '文件失败',
}
const label = (value: string) => labels[value] || value
const active = (item: KnowledgeLibrary) => ['queued', 'running', 'stopping'].includes(item.progress.status)
const deleting = (item: KnowledgeLibrary) => item.progress.status === 'deleting'
const availableLibraries = computed(() => libraries.value.filter(item => !deleting(item)))
function fail(e: unknown, target = error) { target.value = e instanceof Error ? e.message : String(e) }
function replaceLibraries(items: KnowledgeLibrary[]) {
  libraries.value = items
  const available = (id: string) => availableLibraries.value.some(item => item.id === id)
  if (selected.value && !available(selected.value)) resetInspection('')
  if (editor.value?.kind === 'config' && !available(editor.value.library.id) ||
      editor.value?.kind === 'rename' && !available(editor.value.id)) editor.value = null
}
async function refresh() {
  const revision = ++refreshRevision
  const result = await listKnowledge()
  if (disposed || revision !== refreshRevision) return
  replaceLibraries(result.libraries)
  if (result.worker_error) error.value = result.worker_error
}
async function poll() {
  try { await refresh() } catch (e) { fail(e) }
  finally { if (!disposed) timer = setTimeout(poll, 3000) }
}
async function run(work: () => Promise<unknown>, errorTarget = error) {
  busy.value = true; errorTarget.value = ''; message.value = ''
  try { await work() } catch (e) { fail(e, errorTarget) }
  finally { busy.value = false }
}
async function operate(item: KnowledgeLibrary, action: KnowledgeAction) {
  await run(async () => { await operateKnowledge(item.id, action); await refresh() })
}
function edit(item: KnowledgeLibrary) {
  editor.value = editor.value?.kind === 'config' && editor.value.library.id === item.id
    ? null : { kind: 'config', library: item }
}
function beginRename(item: KnowledgeLibrary) {
  if (editor.value?.kind === 'rename' && editor.value.id === item.id) {
    editor.value = null
    return
  }
  draftName.value = item.name
  renameError.value = ''
  editor.value = { kind: 'rename', id: item.id }
}
async function rename(item: KnowledgeLibrary) {
  const name = draftName.value.trim()
  if (!name || busy.value) return
  renameError.value = ''
  busy.value = true
  try {
    const saved = await renameKnowledge(item.id, name)
    libraries.value = libraries.value.map(library => library.id === item.id ? { ...library, name: saved.name } : library)
    editor.value = null
  } catch (e) { renameError.value = e instanceof Error ? e.message : String(e) }
  finally { busy.value = false }
}
async function remove(item: KnowledgeLibrary) {
  if (busy.value || active(item)) return
  if (!window.confirm(`确定删除知识库“${item.name}”吗？此操作不可撤销。\n索引及此库内保存的资料快照将被删除，原始文件和聊天记录不会被删除。`)) return
  await run(async () => {
    await deleteKnowledge(item.id)
    ++refreshRevision
    replaceLibraries(libraries.value.filter(library => library.id !== item.id))
    showMerge.value = false
    message.value = `知识库“${item.name}”已删除。`
  })
}
async function saved(library: KnowledgeLibrary) {
  if (editor.value?.kind === 'create' || editor.value?.kind === 'config' && editor.value.library.id === library.id) {
    editor.value = null
  }
  await run(refresh)
  message.value = `知识库“${library.name}”已保存。`
  if (library.embedding_url) message.value += `Embedding 请求地址：${library.embedding_url}`
  if (library.index_changed) message.value += library.source_mode === 'application'
    ? '。已切换到新索引，旧索引保留；已保存的资料会自动重新索引。'
    : '。已切换到新索引，旧索引保留；请点击“开始 / 增量扫描”。'
}
function resetInspection(id: string) {
  selected.value = id
  mode.value = 'hybrid'; stateFilter.value = ''; results.value = null; sourceId.value = ''
  documents.value = []; cursor.value = null; inspectError.value = ''
}
async function inspect(item: KnowledgeLibrary) {
  resetInspection(selected.value === item.id ? '' : item.id)
  if (selected.value) await loadDocuments()
}
async function loadDocuments(after = 0) {
  const key = selected.value
  await run(async () => {
    const page = await listKnowledgeDocuments(key, after, stateFilter.value)
    if (key === selected.value) { documents.value = page.items; cursor.value = page.next_cursor }
  }, inspectError)
}
async function search() {
  results.value = null
  await run(async () => { results.value = await searchKnowledge(selected.value, query.value, searchMode.value) }, inspectError)
}
async function test(item: KnowledgeLibrary) {
  await run(async () => { const result = await testKnowledge(item.id); await refresh(); message.value = `连接成功，已按模型返回配置为 ${result.dimensions} 维` })
}
async function useDefault(item: KnowledgeLibrary) {
  await run(async () => {
    await setDefaultKnowledgeIndex(item.id); await refresh()
    message.value = `已将“${item.name}”的索引配置用于今后新建和现有尚未配置的知识库；已配置的库保持原设置。`
  })
}
async function merged() {
  showMerge.value = false
  await run(refresh)
  message.value = '资料已合并，原库保留。目标库会自动索引；可在下方查看进度。'
}
onMounted(poll)
onBeforeUnmount(() => { disposed = true; if (timer) clearTimeout(timer) })
</script>

<template>
  <section class="knowledge-panel">
    <div class="knowledge-actions"><ActionButton variant="primary" :disabled="busy" @click="editor = { kind: 'create' }">{{ t('settingsContent.knowledge.addFolder') }}</ActionButton><ActionButton :disabled="busy || availableLibraries.length < 2" @click="showMerge = !showMerge">{{ t('settingsContent.knowledge.merge') }}</ActionButton><ActionButton :disabled="busy" @click="run(refresh)">{{ t('common.refresh') }}</ActionButton></div>
    <p>{{ t('settingsContent.knowledge.scopeHelp') }}</p>
    <p>{{ t('settingsContent.knowledge.defaultIndexHelp') }}</p>
    <KnowledgeMergeForm v-if="showMerge" :libraries="availableLibraries" @merged="merged" @cancel="showMerge = false" />
    <p>{{ t('settingsContent.knowledge.scanHelp') }}</p>
    <p>{{ t('settingsContent.knowledge.diskHelp') }}</p>
    <p v-if="error" class="knowledge-error" role="alert">{{ appErrorMessage(error) }}</p>
    <p v-if="message" role="status">{{ message }}</p>
    <KnowledgeLibraryForm v-if="editor?.kind === 'create'" :library="null" @saved="saved" @cancel="editor = null" />
    <p v-if="!libraries.length && !editor">{{ t('settingsContent.knowledge.noLibraries') }}</p>
    <article v-for="item in libraries" :key="item.id" class="knowledge-card">
      <div class="knowledge-actions"><strong>{{ item.name }}</strong><span>{{ label(item.progress.status) }}</span><span v-if="item.progress.phase !== 'idle'">{{ label(item.progress.phase) }}</span></div>
      <p v-if="item.node_note" class="knowledge-note">{{ t('settingsContent.knowledge.agentNote') }}{{ item.node_note }}</p>
      <p class="knowledge-path">{{ item.source_mode === 'application' ? t('settingsContent.knowledge.savedMaterialSource') : t('settingsContent.knowledge.mixedSource', { folder: item.folder }) }}</p>
      <p><template v-if="item.index_configured !== false">{{ item.embedding_model }} · {{ item.dimensions }} {{ t('settingsContent.knowledge.dimensionsUnit') }} </template><template v-else>{{ t('settingsContent.knowledge.keywordOnly') }} </template>{{ item.allow_mcp ? t('settingsContent.knowledge.mcpAllowed') : t('settingsContent.knowledge.mcpUnavailable') }}</p>
      <p v-if="item.embedding_url" class="knowledge-path">{{ t('settingsDetail.embeddingRequestUrl') }} · {{ item.embedding_url }}</p>
      <div class="knowledge-counts">
        <span v-if="item.source_mode === 'directory'">{{ t('settingsContent.knowledge.scanFound') }} {{ item.progress.discovered.toLocaleString() }} {{ t('settingsContent.knowledge.filesUnit') }}</span>
        <span>{{ t('settingsContent.knowledge.searchable') }} {{ (item.progress.documents.ready || 0).toLocaleString() }} {{ t('settingsContent.knowledge.docsUnit') }}</span>
        <span>{{ t('settingsContent.knowledge.pendingParse') }} {{ ((item.progress.documents.pending || 0) + (item.progress.documents.parsing || 0)).toLocaleString() }}</span>
        <span v-if="item.index_configured !== false">{{ t('settingsContent.knowledge.pendingEmbedding') }} {{ (item.progress.documents.embedding || 0).toLocaleString() }}</span>
        <span>{{ t('settingsContent.knowledge.failed') }} {{ (item.progress.documents.error || 0).toLocaleString() }}</span>
        <span v-if="item.index_configured !== false">{{ t('settingsContent.knowledge.embedded') }} {{ (item.progress.chunks['1'] || 0).toLocaleString() }} {{ t('settingsContent.knowledge.chunks') }}</span>
        <span v-if="item.progress.excluded">{{ t('settingsContent.knowledge.linksSkipped') }} {{ item.progress.excluded }}</span>
      </div>
      <p v-if="item.progress.current_path" class="knowledge-path">{{ t('settingsContent.knowledge.current') }}{{ item.progress.current_path }}</p>
      <p v-if="item.progress.error" class="knowledge-error" role="alert">{{ appErrorMessage(item.progress.error) }}</p>
      <div v-if="!deleting(item)" class="knowledge-actions">
        <ActionButton compact :disabled="busy" :aria-expanded="editor?.kind === 'rename' && editor.id === item.id" @click="beginRename(item)">{{ t('settingsContent.knowledge.rename') }}</ActionButton>
        <ActionButton compact :disabled="busy || active(item)" :aria-expanded="editor?.kind === 'config' && editor.library.id === item.id" @click="edit(item)">{{ t('settingsContent.knowledge.configure') }}</ActionButton>
        <ActionButton compact :disabled="busy || item.index_configured === false" @click="test(item)">{{ t('settingsContent.knowledge.testModel') }}</ActionButton>
        <ActionButton compact :disabled="busy || item.index_configured === false" @click="useDefault(item)">{{ t('settingsContent.knowledge.makeDefault') }}</ActionButton>
        <ActionButton compact :disabled="busy || active(item) || item.progress.status === 'empty' && item.source_mode === 'application' || item.progress.phase !== 'idle'" @click="operate(item, 'scan')">{{ t('settingsContent.knowledge.scan') }}</ActionButton>
        <ActionButton v-if="active(item)" compact :disabled="busy || item.progress.status === 'stopping'" @click="operate(item, 'pause')">{{ t('settingsContent.knowledge.pause') }}</ActionButton>
        <ActionButton v-else-if="item.progress.phase !== 'idle'" compact :disabled="busy" @click="operate(item, 'resume')">{{ t('settingsContent.knowledge.resume') }}</ActionButton>
        <ActionButton compact :disabled="busy || active(item) || !item.progress.documents.error" @click="operate(item, 'retry')">{{ t('settingsContent.knowledge.retryFiles') }}</ActionButton>
        <ActionButton compact :disabled="busy" :aria-expanded="selected === item.id" @click="inspect(item)">{{ t('settingsContent.knowledge.searchTest') }}</ActionButton>
        <ActionButton compact class="knowledge-delete" :disabled="busy || active(item)" :title="active(item) ? '请先暂停索引任务并等待其停止' : undefined" @click="remove(item)">{{ t('settingsContent.knowledge.delete') }}</ActionButton>
      </div>
      <div v-else class="knowledge-actions">
        <p>{{ t('settingsContent.knowledge.deletePending') }}</p>
        <ActionButton compact class="knowledge-delete" :disabled="busy" @click="remove(item)">{{ t('settingsContent.knowledge.retryDelete') }}</ActionButton>
      </div>
      <small>{{ t('settingsContent.knowledge.libraryId') }}{{ item.id }}</small>
      <form v-if="editor?.kind === 'rename' && editor.id === item.id" class="knowledge-rename" @submit.prevent="rename(item)">
        <label>{{ t('settingsContent.knowledge.libraryName') }}<FormTextInput v-model="draftName" required maxlength="120" :disabled="busy" /></label>
        <p v-if="renameError" class="knowledge-error" role="alert">{{ appErrorMessage(renameError) }}</p>
        <div class="knowledge-actions">
          <ActionButton compact variant="primary" type="submit" :disabled="busy || !draftName.trim() || draftName.trim() === item.name">{{ t('settingsContent.knowledge.saveName') }}</ActionButton>
          <ActionButton compact :disabled="busy" @click="editor = null">{{ t('common.cancel') }}</ActionButton>
        </div>
      </form>
      <KnowledgeLibraryForm v-if="editor?.kind === 'config' && editor.library.id === item.id"
        :library="editor.library" @saved="saved" @cancel="editor = null" />
      <section v-if="selected === item.id" class="knowledge-inspect">
        <h3>{{ item.name }} {{ t('settingsContent.knowledge.documentsSearch') }}</h3>
        <KnowledgeApplicationSources :library-id="item.id" />
        <p v-if="keywordOnly">{{ t('settingsContent.knowledge.keywordMode') }}</p>
        <form class="knowledge-actions" @submit.prevent="search">
          <FormTextInput v-model="query" required :placeholder="t('settingsContent.knowledge.queryHint')" :aria-label="t('settingsContent.knowledge.query')" />
          <FormSelect v-model="searchMode" :aria-label="t('settingsContent.knowledge.searchMode')"><option value="hybrid" :disabled="keywordOnly">{{ t('settingsContent.knowledge.hybrid') }}</option><option value="semantic" :disabled="keywordOnly">{{ t('settingsContent.knowledge.semantic') }}</option><option value="keyword">{{ t('settingsContent.knowledge.keyword') }}</option></FormSelect>
          <ActionButton type="submit" :disabled="busy">{{ t('settingsContent.knowledge.search') }}</ActionButton>
        </form>
        <p v-if="inspectError" class="knowledge-error" role="alert">{{ appErrorMessage(inspectError) }}</p>
        <template v-if="results">
          <p v-if="results.partial">{{ t('settingsContent.knowledge.partialIndex') }}</p>
          <p v-if="!results.matches.length">{{ t('settingsContent.knowledge.noMatches') }}</p>
          <article v-for="hit in results.matches" :key="hit.chunk_id" class="knowledge-hit">
            <strong>{{ hit.title || hit.path }}</strong><span> · {{ knowledgeCitation(hit) }} · {{ hit.channels.join(' + ') }}</span>
            <small v-if="hit.source_kind === 'imported'">{{ t('settingsContent.knowledge.mergedSnapshot') }}<span v-for="origin in hit.provenance" :key="`${origin.library_id}:${origin.path}`"> · {{ libraries.find(item => item.id === origin.library_id)?.name }} / {{ origin.path }}</span></small>
            <ActionButton v-if="hit.source_kind === 'application' && hit.source_id" compact @click="sourceId = hit.source_id">{{ hit.title }} {{ t('settingsContent.knowledge.sourceLink') }}</ActionButton>
            <p v-if="hit.warning">{{ hit.warning }}</p><p v-if="hit.document_state !== 'ready'">{{ t('settingsContent.knowledge.previousIndex') }}</p>
            <pre>{{ hit.text }}</pre>
          </article>
        </template>
        <div class="knowledge-actions">
          <FormSelect v-model="stateFilter" :aria-label="t('settingsContent.knowledge.documentStatus')"><option value="">{{ t('settingsContent.knowledge.allStates') }}</option><option value="error">{{ t('settingsContent.knowledge.failedFiles') }}</option><option value="ready">{{ t('settingsContent.knowledge.completed') }}</option><option value="pending">{{ t('settingsContent.knowledge.pending') }}</option><option v-if="!keywordOnly" value="embedding">{{ t('settingsContent.knowledge.pendingEmbedding') }}</option></FormSelect>
          <ActionButton :disabled="busy" @click="loadDocuments()">{{ t('settingsContent.knowledge.firstPage') }}</ActionButton>
          <ActionButton :disabled="busy || cursor === null" @click="loadDocuments(cursor!)">{{ t('settingsContent.knowledge.nextPage') }}</ActionButton>
        </div>
        <ul class="knowledge-documents"><li v-for="doc in documents" :key="doc.id"><strong>{{ doc.title || doc.path }}</strong> · {{ label(doc.state) }} · {{ doc.chunk_count }} {{ t('settingsContent.knowledge.chunks') }}
          <small v-if="doc.source_kind === 'imported'">{{ t('settingsContent.knowledge.mergedSnapshot') }}<span v-for="origin in doc.provenance" :key="`${origin.library_id}:${origin.path}`"> · {{ libraries.find(item => item.id === origin.library_id)?.name }} / {{ origin.path }}</span></small>
          <ActionButton v-if="doc.source_kind === 'application' && doc.source_id" compact @click="sourceId = doc.source_id">{{ t('settingsContent.knowledge.viewSource') }}</ActionButton>
          <p v-if="doc.error" class="knowledge-error">{{ appErrorMessage(doc.error) }}</p><p v-if="doc.warning">{{ doc.warning }}</p></li></ul>
      </section>
    </article>
    <p>{{ t('knowledge.accessHint', { tool: 'get_knowledge' }) }}</p>
  </section>
  <KnowledgeSourceDialog v-if="sourceId" :library-id="selected" :entry-id="sourceId" @close="sourceId = ''" />
</template>

<style src="./KnowledgeSettingsPanel.css"></style>
