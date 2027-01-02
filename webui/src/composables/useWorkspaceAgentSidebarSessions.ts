import { computed, ref, watch, type ComputedRef } from 'vue'
import {
  clearArchivedSessions,
  createNodeSession,
  listNodeSessions,
  markGroupTasksRead,
  moveNodeSession,
  updateNodeSession,
  type NodeSession,
  type SessionTarget,
} from '../nodeSessionsApi'
import { forgetNodeSessionScrollPosition } from './nodeSessionScrollPositions'
import { isGroupSession, partitionNodeSessions, pickInitialSession } from './nodeSessionPartitions'
import { useNodeSessionUpdates } from './useNodeSessionUpdates'
import { acknowledgeSessionWorkAlerts } from './useWorkAlerts'

export function useWorkspaceAgentSidebarSessions(options: {
  graphId: () => string
  nodeId: () => string
  sessionSupported: () => boolean
  activeSessionId: () => string
  readOnly: () => boolean
  sessionRequest: () => { id: string | null } | undefined
  onSessionsLoaded: (payload: {
    graphId: string
    nodeId: string
    sessions: NodeSession[]
    initialSession: NodeSession | null
    requestedSession: NodeSession | null
    requestError: string
  }) => void
  onSessionsUpdated: (payload: { graphId: string; nodeId: string; sessions: NodeSession[] }) => void
  onOpenSession: (payload: {
    graphId: string
    nodeId: string
    session: NodeSession
    requestedReadCompletionId: string | null
  }) => void
  onOpenAgent: (payload: { graphId: string; nodeId: string }) => void
  onTargetChanged?: () => void
}) {
  const sessions = ref<NodeSession[]>([])
  const loading = ref(false)
  const busy = ref(false)
  const error = ref('')
  const retry = ref(0)
  const renamingId = ref('')
  const renameTitle = ref('')

  const target: ComputedRef<SessionTarget> = computed(() => ({
    graphId: options.graphId(),
    nodeId: options.nodeId(),
  }))
  const storageKey = computed(() => `agentpark:last-session:${JSON.stringify([options.graphId(), options.nodeId()])}`)
  const partitions = computed(() => partitionNodeSessions(sessions.value))
  const activeSession = computed(() => sessions.value.find(item => item.id === options.activeSessionId()))
  const selectedIsGroup = computed(() => Boolean(activeSession.value && !activeSession.value.archived && isGroupSession(activeSession.value)))
  const groupSummaryTitle = computed(() => partitions.value.groupProcessing
    ? '组消息中有正在处理的会话'
    : partitions.value.groupUnreadCount ? `组消息中有 ${partitions.value.groupUnreadCount} 条未读` : undefined)
  const inlineEditor = computed(() => renamingId.value ? { id: renamingId.value, title: renameTitle.value } : null)

  function rememberSession(id: string) {
    try { localStorage.setItem(storageKey.value, id) } catch { /* Storage is optional. */ }
  }

  function readRememberedSession(): string {
    try { return localStorage.getItem(storageKey.value) || '' } catch { return '' }
  }

  function applyLiveSessions(rows: NodeSession[]) {
    sessions.value = rows
    options.onSessionsUpdated({ graphId: options.graphId(), nodeId: options.nodeId(), sessions: rows })
  }

  const { refresh, problem: statusProblem } = useNodeSessionUpdates(
    target,
    () => options.sessionSupported() && !loading.value && !busy.value,
    applyLiveSessions,
  )

  watch(
    [target, options.sessionSupported, retry, options.sessionRequest],
    async ([nodeTarget, supported, , request], _, onCleanup) => {
      const controller = new AbortController()
      onCleanup(() => controller.abort())
      renamingId.value = ''
      options.onTargetChanged?.()
      if (!supported) {
        sessions.value = []
        loading.value = false
        error.value = ''
        return
      }
      loading.value = true
      error.value = ''
      try {
        const result = await listNodeSessions(nodeTarget, controller.signal)
        if (controller.signal.aborted) return
        sessions.value = result.sessions
        const requestedSession = request?.id != null
          ? result.sessions.find(item => item.id === request.id) ?? null
          : null
        const requestError = request?.id != null && !requestedSession
          ? '落盘结果对应的会话已不可用。'
          : ''
        if (requestError) error.value = requestError
        const initialSession = pickInitialSession(result.sessions, readRememberedSession()) ?? null
        options.onSessionsLoaded({
          graphId: nodeTarget.graphId,
          nodeId: nodeTarget.nodeId,
          sessions: result.sessions,
          initialSession,
          requestedSession,
          requestError,
        })
      } catch (cause) {
        if (!controller.signal.aborted) error.value = cause instanceof Error ? cause.message : String(cause)
      } finally {
        if (!controller.signal.aborted) loading.value = false
      }
    },
    { immediate: true },
  )

  function selectFromList(id: string) {
    const row = sessions.value.find(item => item.id === id)
    if (!row) return
    rememberSession(row.id)
    renamingId.value = ''
    error.value = ''
    options.onOpenSession({
      graphId: options.graphId(),
      nodeId: options.nodeId(),
      session: row,
      requestedReadCompletionId: row.unread_completion_id ?? null,
    })
  }

  async function mutate(action: () => Promise<void>) {
    if (options.readOnly() || busy.value || !options.sessionSupported()) return
    busy.value = true
    error.value = ''
    try {
      await action()
    } catch (cause) {
      error.value = cause instanceof Error ? cause.message : String(cause)
      refresh()
    } finally {
      busy.value = false
    }
  }

  function addSession() {
    const nodeTarget = target.value
    void mutate(async () => {
      const created = await createNodeSession(nodeTarget)
      if (target.value.graphId !== nodeTarget.graphId || target.value.nodeId !== nodeTarget.nodeId) return
      sessions.value = [created, ...sessions.value.filter(item => item.id !== created.id)]
      rememberSession(created.id)
      options.onSessionsUpdated({ graphId: nodeTarget.graphId, nodeId: nodeTarget.nodeId, sessions: sessions.value })
      options.onOpenSession({
        graphId: nodeTarget.graphId,
        nodeId: nodeTarget.nodeId,
        session: created,
        requestedReadCompletionId: null,
      })
      refresh()
    })
  }

  function readGroupTasks(completions: Record<string, string>) {
    const nodeTarget = target.value
    void mutate(async () => {
      const { read_completion_cursors } = await markGroupTasksRead(nodeTarget, completions)
      for (const [id, cursor] of Object.entries(read_completion_cursors)) {
        if (cursor) acknowledgeSessionWorkAlerts(nodeTarget, id, cursor)
      }
      if (target.value.graphId === nodeTarget.graphId && target.value.nodeId === nodeTarget.nodeId) refresh()
    })
  }

  function move(id: string, anchor: string, position: 'before' | 'after') {
    const nodeTarget = target.value
    void mutate(async () => {
      await moveNodeSession(nodeTarget, id, anchor, position)
      applyLiveSessions((await listNodeSessions(nodeTarget)).sessions)
    })
  }

  function clearArchived(rows: NodeSession[]) {
    if (!rows.length || !window.confirm(`永久清除这 ${rows.length} 个已归档会话及其聊天记录？已沉淀的知识库原文会保留。`)) return
    const ids = rows.map(row => row.id)
    const nodeTarget = target.value
    void mutate(async () => {
      await clearArchivedSessions(nodeTarget, ids)
      for (const id of ids) forgetNodeSessionScrollPosition(nodeTarget, id)
      applyLiveSessions((await listNodeSessions(nodeTarget)).sessions)
    })
  }

  function beginRename(id: string) {
    if (busy.value || loading.value || options.readOnly()) return
    const row = sessions.value.find(item => item.id === id)
    if (!row) return
    renamingId.value = id
    renameTitle.value = row.title
  }

  function cancelRename() {
    if (!busy.value) renamingId.value = ''
  }

  function saveTitle() {
    if (!renamingId.value || busy.value) return
    const id = renamingId.value
    const current = sessions.value.find(item => item.id === id)
    const nextTitle = renameTitle.value.trim()
    if (!nextTitle || nextTitle === current?.title) {
      renamingId.value = ''
      return
    }
    const nodeTarget = target.value
    void mutate(async () => {
      const updated = await updateNodeSession(nodeTarget, id, { title: nextTitle })
      if (target.value.graphId !== nodeTarget.graphId || target.value.nodeId !== nodeTarget.nodeId) return
      sessions.value = sessions.value.map(row => row.id === updated.id ? updated : row)
      renamingId.value = ''
      options.onSessionsUpdated({ graphId: nodeTarget.graphId, nodeId: nodeTarget.nodeId, sessions: sessions.value })
    })
  }

  function openPreferredSession(): boolean {
    if (!options.sessionSupported()) {
      options.onOpenAgent({ graphId: options.graphId(), nodeId: options.nodeId() })
      return true
    }
    const initial = pickInitialSession(sessions.value, readRememberedSession())
    if (!initial) return false
    rememberSession(initial.id)
    options.onOpenSession({
      graphId: options.graphId(),
      nodeId: options.nodeId(),
      session: initial,
      requestedReadCompletionId: initial.unread_completion_id ?? null,
    })
    return true
  }

  function getSession(id: string): NodeSession | undefined {
    return sessions.value.find(item => item.id === id)
  }

  return {
    sessions,
    loading,
    busy,
    error,
    retry,
    renameTitle,
    partitions,
    activeSession,
    selectedIsGroup,
    groupSummaryTitle,
    inlineEditor,
    statusProblem,
    refresh,
    selectFromList,
    addSession,
    readGroupTasks,
    move,
    clearArchived,
    beginRename,
    cancelRename,
    saveTitle,
    openPreferredSession,
    getSession,
  }
}
