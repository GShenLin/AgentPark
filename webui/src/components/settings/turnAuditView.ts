import { computed, ref, shallowRef } from 'vue'
import { getActiveApiBase } from '../../api'
import { getAccessUsername } from '../../accessIdentity'
import {
  getTurnAudit, listTurnAudits,
  type TurnAuditDetailDocument, type TurnAuditListDocument, type TurnAuditSummary,
} from '../../settingsApi'

export function turnKey(turn: TurnAuditSummary) {
  return `${turn.graph_id}:${turn.node_id}:${turn.session_id}:${turn.trace_id}`
}

function localDate() {
  const now = new Date()
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`
}

function contextKey() {
  return JSON.stringify([getActiveApiBase(), getAccessUsername()])
}

// Retain one view in memory across settings/tab remounts. Reopening renders the
// last successful snapshot immediately and revalidates it in the background.
let retained: { context: string; day: string; view: ReturnType<typeof createTurnAuditView> } | null = null

export function useTurnAuditView() {
  const context = contextKey()
  const day = localDate()
  if (!retained || retained.context !== context || retained.day !== day) {
    retained = { context, day, view: createTurnAuditView() }
  }
  return retained.view
}

export function createTurnAuditView() {
  const context = contextKey()
  const startDate = ref(localDate())
  const endDate = ref(localDate())
  const graphId = ref('')
  const nodeId = ref('')
  const catalog = shallowRef<TurnAuditListDocument | null>(null)
  const selectedTurnKey = ref('')
  const detail = shallowRef<TurnAuditDetailDocument | null>(null)
  const loadingList = ref(false)
  const loadingDetail = ref(false)
  const error = ref('')
  const turns = computed(() => catalog.value?.turns || [])
  const selectedTurn = computed(() => turns.value.find(turn => turnKey(turn) === selectedTurnKey.value) || null)
  const scopeKey = () => JSON.stringify([startDate.value, endDate.value, graphId.value, nodeId.value])
  let listGeneration = 0
  let detailGeneration = 0
  let requestedScope = ''
  let catalogScope = ''
  let requestedTurn = ''

  async function loadTurns() {
    const scope = scopeKey()
    if (loadingList.value && requestedScope === scope) return
    const generation = ++listGeneration
    requestedScope = scope
    if (catalogScope !== scope) {
      catalog.value = null
      detail.value = null
      selectedTurnKey.value = ''
      ++detailGeneration
      loadingDetail.value = false
    }
    loadingList.value = true
    error.value = ''
    try {
      const next = await listTurnAudits(startDate.value, endDate.value, graphId.value, nodeId.value)
      if (generation !== listGeneration || scope !== scopeKey() || context !== contextKey()) return
      catalog.value = next
      catalogScope = scope
      if (!next.turns.some(turn => turnKey(turn) === selectedTurnKey.value)) {
        selectedTurnKey.value = next.turns[0] ? turnKey(next.turns[0]) : ''
      }
      // Listing and detail have independent loading states; the list is usable
      // while the selected chain is still being fetched.
      void loadDetail(selectedTurn.value)
    } catch (e: unknown) {
      if (generation === listGeneration && scope === scopeKey() && context === contextKey()) {
        error.value = e instanceof Error ? e.message : String(e)
      }
    } finally {
      if (generation === listGeneration) loadingList.value = false
    }
  }

  async function loadDetail(turn: TurnAuditSummary | null) {
    const key = turn ? turnKey(turn) : ''
    if (loadingDetail.value && requestedTurn === key) return
    const generation = ++detailGeneration
    requestedTurn = key
    selectedTurnKey.value = key
    if (!turn || (detail.value && turnKey(detail.value.turn) !== key)) detail.value = null
    if (!turn) {
      loadingDetail.value = false
      return
    }
    const scope = scopeKey()
    loadingDetail.value = true
    error.value = ''
    try {
      const next = await getTurnAudit(turn.trace_id, turn.graph_id, turn.node_id, turn.session_id)
      if (generation !== detailGeneration || scope !== scopeKey() || context !== contextKey()) return
      detail.value = next
    } catch (e: unknown) {
      if (generation === detailGeneration && scope === scopeKey() && context === contextKey()) {
        error.value = e instanceof Error ? e.message : String(e)
      }
    } finally {
      if (generation === detailGeneration) loadingDetail.value = false
    }
  }

  function changeScope() {
    void loadTurns()
  }

  return {
    startDate, endDate, graphId, nodeId, catalog, selectedTurnKey, detail,
    loadingList, loadingDetail, error, turns, selectedTurn, loadTurns, loadDetail, changeScope,
  }
}
