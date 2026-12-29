import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import { getActiveApiBase, requestApiJson, type GraphInfo, type NodeInstanceConfigListResponse } from '../api'
import { t } from '../i18n'
import { commitConversationImport, discardImportPreview, listConversationSources, listImportedConversations,
  listLocalConversations, parseConversationExport, previewConversationImport, readImportedConversation,
  resumeImportedConversation, type ConversationSource, type ExportConversation, type ImportItem, type ImportPreview,
  type ImportResult, type ResumedImportSession, type SourceConversation } from '../conversationImportApi'

export function useConversationImport(target: { graphId: string; nodeId: string }) {
  const base = getActiveApiBase()
  const source = ref('agentpark'), sourceGraph = ref(target.graphId), query = ref('')
  const sources = ref<ConversationSource[]>([]), graphs = ref<GraphInfo[]>([])
  const conversations = shallowRef<SourceConversation[]>([]), exports = shallowRef<ExportConversation[]>([])
  const selected = ref<string[]>([]), preview = ref<ImportPreview | null>(null), result = ref<ImportResult | null>(null)
  const imported = ref<ImportItem[]>([]), busy = ref(false), loading = ref(false), error = ref('')
  const resumedSession = ref<ResumedImportSession | null>(null)
  const original = ref(''), originalNext = ref<number | null>(null), originalId = ref('')
  let generation = 0, alive = true
  const selectedSource = computed(() => sources.value.find(item => item.id === source.value))
  const isFile = computed(() => source.value.endsWith('_file'))
  const filtered = computed(() => conversations.value.filter(item => item.title.toLowerCase().includes(query.value.toLowerCase())))
  const messageCount = computed(() => preview.value?.conversations.reduce((sum, item) => sum + item.message_count, 0) || 0)
  const fail = (cause: unknown) => { if (alive) error.value = cause instanceof Error ? cause.message : String(cause) }

  async function forgetPreview() {
    const old = preview.value
    preview.value = null
    if (old) await discardImportPreview(base, target.graphId, target.nodeId, old.preview_id)
  }

  async function refreshImported() {
    const value = await listImportedConversations(base, target.graphId, target.nodeId)
    if (alive) imported.value = value.conversations
  }

  async function load() {
    const current = ++generation
    loading.value = true; error.value = ''; conversations.value = []; selected.value = []
    exports.value = []; query.value = ''; result.value = null
    try {
      await forgetPreview()
      if (!selectedSource.value?.available || isFile.value) return
      let rows: SourceConversation[]
      if (source.value !== 'agentpark') rows = (await listLocalConversations(base, source.value)).conversations
      else {
        const data: NodeInstanceConfigListResponse = await requestApiJson(base,
          `/api/nodes/instances/configs?graph_id=${encodeURIComponent(sourceGraph.value)}&view=board`)
        rows = data.nodes.map(node => ({ id: node.node_id, title: node.node_id,
          available: !(sourceGraph.value === target.graphId && node.node_id === target.nodeId) && node.state !== 'working',
          reason: node.state === 'working' ? t('import.waitIdle') : t('import.sameNode') }))
      }
      if (current === generation && alive) conversations.value = rows
    } catch (cause) { if (current === generation) fail(cause) }
    finally { if (current === generation && alive) loading.value = false }
  }

  async function initialize() {
    loading.value = true
    try {
      const data = await listConversationSources(base)
      const graphData: { graphs: GraphInfo[] } = await requestApiJson(base, '/api/graphs')
      if (!alive) return
      sources.value = data.sources; graphs.value = graphData.graphs
      await refreshImported()
      await load()
    } catch (cause) { fail(cause) }
    finally { if (alive) loading.value = false }
  }

  async function refreshSources() {
    loading.value = true; error.value = ''
    try {
      const data = await listConversationSources(base)
      if (!alive) return
      sources.value = data.sources
      await load()
    } catch (cause) { fail(cause) }
    finally { if (alive) loading.value = false }
  }

  async function fileChanged(file?: File) {
    if (!file) return
    const current = ++generation, provider = source.value
    loading.value = true; error.value = ''; result.value = null
    conversations.value = []; exports.value = []; selected.value = []
    try {
      await forgetPreview()
      if (file.size > 128 * 1024 * 1024) throw new Error(t('import.fileTooLarge'))
      if (provider !== 'chatgpt_file' && provider !== 'claude_file') throw new Error('Invalid file source')
      const data = parseConversationExport(await file.text(), provider)
      if (current !== generation || !alive) return
      exports.value = data; conversations.value = data
    } catch (cause) { if (current === generation) fail(cause) }
    finally { if (current === generation && alive) loading.value = false }
  }

  function toggle(id: string) {
    if (busy.value || loading.value || preview.value) return
    if (selected.value.includes(id)) selected.value = selected.value.filter(value => value !== id)
    else if (selected.value.length < 50) selected.value.push(id)
    else error.value = t('import.selectionLimit')
  }

  async function prepare() {
    if (!selected.value.length || busy.value) return
    busy.value = true; error.value = ''; result.value = null
    try {
      const command = isFile.value
        ? { source: source.value, conversations: exports.value.filter(item => selected.value.includes(item.id)).map(item => item.raw) }
        : { source: source.value, ids: [...selected.value], ...(source.value === 'agentpark' ? { source_graph: sourceGraph.value } : {}) }
      const value = await previewConversationImport(base, target.graphId, target.nodeId, command)
      if (alive) preview.value = value
    } catch (cause) { fail(cause) }
    finally { if (alive) busy.value = false }
  }

  async function save() {
    if (!preview.value || busy.value) return
    busy.value = true; error.value = ''
    try {
      const value = await commitConversationImport(base, target.graphId, target.nodeId, preview.value.preview_id)
      if (!alive) return
      result.value = value
      await refreshImported()
    } catch (cause) { fail(cause) }
    finally { if (alive) busy.value = false }
  }

  async function readOriginal(id: string, more = false) {
    if (busy.value) return
    busy.value = true; error.value = ''
    if (!more) { original.value = ''; originalNext.value = null; originalId.value = id }
    try {
      const value = await readImportedConversation(base, target.graphId, target.nodeId, id, more ? originalNext.value || 0 : 0)
      if (alive) { original.value += value.content; originalNext.value = value.next_offset }
    } catch (cause) { fail(cause) }
    finally { if (alive) busy.value = false }
  }

  async function resumeImported(id: string) {
    if (busy.value) return
    busy.value = true; error.value = ''; resumedSession.value = null
    try {
      const value = await resumeImportedConversation(base, target.graphId, target.nodeId, id)
      if (alive) resumedSession.value = value
    } catch (cause) { fail(cause) }
    finally { if (alive) busy.value = false }
  }

  async function revise() { try { await forgetPreview() } catch (cause) { fail(cause) } }
  watch([source, sourceGraph], () => { void load() })
  onBeforeUnmount(() => { alive = false; generation++ })
  return { source, sourceGraph, query, sources, graphs, selectedSource, isFile, filtered, selected,
    preview, result, imported, resumedSession, busy, loading, error, messageCount, original, originalNext,
    originalId, initialize, load, fileChanged, toggle, prepare, save, readOriginal, resumeImported, revise, refreshSources }
}
