import { computed, onScopeDispose, ref, watch } from 'vue'
import { groupApi, type AgentGroup } from '../groups/groupApi'
import { loadGraphKnowledge, loadKnowledgeOptions, saveGraphKnowledge, type KnowledgeOption } from '../knowledgeSelection'
import { withPersistedCapabilityState } from '../components/agent-board/capabilitySchemaState'

export type KnowledgeScope = { graphId: string; group?: AgentGroup }

export function useKnowledgeSelection(scope: () => KnowledgeScope, updated: () => void) {
  const selected = ref<string[]>([])
  const available = ref<KnowledgeOption[]>([])
  const loading = ref(false)
  const saving = ref(false)
  const loaded = ref(false)
  const error = ref('')
  const saved = ref(false)
  let generation = 0
  onScopeDispose(() => { generation++ })
  let groupRevision = 0
  const key = computed(() => JSON.stringify([scope().graphId, scope().group?.id]))
  const options = computed(() => withPersistedCapabilityState({ knowledge_ids: { options: available.value } },
    { knowledge_ids: selected.value }).knowledge_ids.options as KnowledgeOption[])

  watch(key, () => {
    generation++
    selected.value = []; available.value = []; loaded.value = false
    loading.value = false; saving.value = false; error.value = ''; saved.value = false
  }, { flush: 'sync' })

  watch(() => scope().group, group => {
    if (group && !saving.value && !loading.value) {
      selected.value = [...group.knowledge_ids]
      groupRevision = group.revision
    }
  })

  async function load() {
    const current = scope(), captured = ++generation
    loading.value = true; loaded.value = false; error.value = ''; saved.value = false
    try {
      const [catalog, selection] = await Promise.all([
        loadKnowledgeOptions(), current.group ? groupApi.get(current.graphId, current.group.id) : loadGraphKnowledge(current.graphId),
      ])
      if (captured !== generation) return
      available.value = catalog.options
      selected.value = [...selection.knowledge_ids]
      if ('revision' in selection && typeof selection.revision === 'number') groupRevision = selection.revision
      loaded.value = true
    } catch (reason) {
      if (captured === generation) error.value = reason instanceof Error ? reason.message : String(reason)
    } finally { if (captured === generation) loading.value = false }
  }

  async function toggle(id: string) {
    if (!loaded.value || saving.value || loading.value) return
    const current = scope(), captured = generation
    const next = selected.value.includes(id) ? selected.value.filter(value => value !== id) : [...selected.value, id]
    saving.value = true; error.value = ''; saved.value = false
    try {
      const result = current.group
        ? await groupApi.configure(current.graphId, current.group.id, { expected_revision: groupRevision, knowledge_ids: next })
        : await saveGraphKnowledge(current.graphId, selected.value, next)
      if (captured !== generation) return
      selected.value = [...result.knowledge_ids]
      if ('revision' in result && typeof result.revision === 'number') groupRevision = result.revision
      saved.value = true
      updated()
    } catch (reason) {
      if (captured === generation) error.value = reason instanceof Error ? reason.message : String(reason)
    } finally { if (captured === generation) saving.value = false }
  }

  return { key, selected, options, loading, saving, loaded, error, saved, load, toggle }
}
