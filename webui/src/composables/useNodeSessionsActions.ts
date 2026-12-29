import { nextTick, ref, type ComputedRef, type Ref } from 'vue'
import type { MessageSendTiming } from '../messageSendTiming'
import {
  clearArchivedSessions,
  copyNodeSession,
  createNodeSession,
  listNodeSessions,
  markGroupTasksRead,
  moveNodeSession,
  sendSessionDraft,
  updateNodeSession,
  type NodeSession,
  type SessionTarget,
} from '../nodeSessionsApi'
import { acknowledgeSessionWorkAlerts } from './useWorkAlerts'
import { forgetNodeSessionScrollPosition } from './nodeSessionScrollPositions'
import { pickNextSessionAfterArchive } from './nodeSessionPartitions'

type NodeSessionsActionOptions = {
  target: ComputedRef<SessionTarget>
  storageKey: ComputedRef<string>
  sessions: Ref<NodeSession[]>
  selectedId: Ref<string>
  session: ComputedRef<NodeSession | undefined>
  loading: Ref<boolean>
  busy: Ref<boolean>
  error: Ref<string>
  notice: Ref<string>
  isActive: () => boolean
  isReadOnly: () => boolean
  isMobile: () => boolean
  getScrollScope: () => string | undefined
  getGraphId: () => string
  getNodeId: () => string
  select: (id: string, remember?: boolean) => boolean
  applySessions: (rows: NodeSession[]) => void
  refresh: () => void
  focusChatInput: () => void
}

export function useNodeSessionsActions(options: NodeSessionsActionOptions) {
  const title = ref('')
  const renaming = ref(false)

  async function mutate(action: () => Promise<void>) {
    if (!options.isActive() || options.isReadOnly() || options.busy.value) return
    options.busy.value = true
    options.error.value = ''
    options.notice.value = ''
    try {
      await action()
    } catch (cause) {
      options.error.value = cause instanceof Error ? cause.message : String(cause)
      options.refresh()
    } finally {
      options.busy.value = false
    }
  }

  async function openNewSession(nodeTarget: SessionTarget, focusInput = false) {
    const selection = options.selectedId.value
    const result = await createNodeSession(nodeTarget)
    if (options.target.value !== nodeTarget) return
    options.sessions.value.unshift(result)
    const opened = options.selectedId.value === selection && options.select(result.id)
    options.refresh()
    if (opened && focusInput) {
      await nextTick()
      if (options.selectedId.value === result.id) options.focusChatInput()
    }
  }

  function add() {
    void mutate(() => openNewSession(options.target.value, true))
  }

  function readGroupTasks(completions: Record<string, string>) {
    const nodeTarget = options.target.value
    void mutate(async () => {
      const { read_completion_cursors } = await markGroupTasksRead(nodeTarget, completions)
      for (const [id, cursor] of Object.entries(read_completion_cursors)) {
        if (cursor) acknowledgeSessionWorkAlerts(nodeTarget, id, cursor)
      }
      if (nodeTarget === options.target.value) options.refresh()
    })
  }

  async function openSentSession(id: string) {
    const nodeTarget = options.target.value
    const selection = options.selectedId.value
    try {
      const result = await listNodeSessions(nodeTarget)
      if (options.target.value !== nodeTarget) return
      options.sessions.value = result.sessions
      if (options.selectedId.value !== selection) return
      if (options.select(id)) {
        await nextTick()
        options.focusChatInput()
      }
    } catch (cause) {
      if (options.target.value === nodeTarget) {
        options.error.value = cause instanceof Error ? cause.message : String(cause)
      }
    }
  }

  function copySelectedSession(upToMessageId?: string) {
    const source = options.session.value
    if (!source || source.processing || options.loading.value) return
    const nodeTarget = options.target.value
    void mutate(async () => {
      const result = upToMessageId
        ? await copyNodeSession(nodeTarget, source.id, upToMessageId)
        : await copyNodeSession(nodeTarget, source.id)
      if (options.target.value !== nodeTarget) return
      options.sessions.value = [result, ...options.sessions.value.filter(row => row.id !== result.id)]
      if (options.selectedId.value === source.id && options.select(result.id) && upToMessageId && !options.isMobile()) {
        await nextTick()
        if (options.selectedId.value === result.id) options.focusChatInput()
      }
      options.refresh()
    })
  }

  function move(id: string, anchor: string, position: 'before' | 'after') {
    void mutate(async () => {
      await moveNodeSession(options.target.value, id, anchor, position)
      options.applySessions((await listNodeSessions(options.target.value)).sessions)
    })
  }

  function clearArchived(rows: NodeSession[]) {
    if (!rows.length || !window.confirm(`永久清除这 ${rows.length} 个已归档会话及其聊天记录？已沉淀的知识库原文会保留。`)) return
    const ids = rows.map(row => row.id)
    void mutate(async () => {
      await clearArchivedSessions(options.target.value, ids)
      for (const id of ids) forgetNodeSessionScrollPosition(options.target.value, id, options.getScrollScope())
      options.applySessions((await listNodeSessions(options.target.value)).sessions)
    })
  }

  function beginRename(id: string) {
    if (options.busy.value || options.loading.value) return
    const row = options.sessions.value.find(item => item.id === id)
    if (!row) return
    if (options.selectedId.value !== id) options.select(id)
    title.value = row.title
    renaming.value = true
  }

  function cancelRename() {
    if (!options.busy.value) renaming.value = false
  }

  function saveTitle() {
    if (!renaming.value || options.busy.value) return
    const name = title.value.trim()
    if (!name || name === options.session.value?.title) cancelRename()
    else update({ title: name })
  }

  function update(changes: Partial<Pick<NodeSession, 'title' | 'archived'>>) {
    const id = options.selectedId.value
    const nodeTarget = options.target.value
    void mutate(async () => {
      const result = await updateNodeSession(nodeTarget, id, changes)
      if (options.target.value !== nodeTarget) return
      const index = options.sessions.value.findIndex(row => row.id === id)
      options.sessions.value = options.sessions.value.map(row => row.id === result.id ? result : row)
      if (options.selectedId.value !== id) return
      renaming.value = false
      if (changes.archived !== true || !result.archived) return

      const next = pickNextSessionAfterArchive(options.sessions.value, index, result)
      if (next) {
        options.select(next.id)
        return
      }
      options.selectedId.value = ''
      try {
        if (localStorage.getItem(options.storageKey.value) === id) {
          localStorage.removeItem(options.storageKey.value)
        }
      } catch { /* Storage is optional. */ }
      await openNewSession(nodeTarget)
    })
  }

  async function sendMessage(id: string, revision: string, timing: MessageSendTiming) {
    const { graphId, nodeId } = options.target.value
    timing.mark('request')
    const result = await sendSessionDraft({ graphId, nodeId }, id, revision, timing.traceId)
    timing.mark('acknowledged')
    if (result.session_title && graphId === options.getGraphId() && nodeId === options.getNodeId()) {
      const row = options.sessions.value.find(item => item.id === id)
      if (row && (row.title_source === 'pending' || row.title_source === null)) {
        row.title = result.session_title
        row.title_source = 'automatic'
      }
    }
    return result.draft_revision
  }

  return {
    title,
    renaming,
    add,
    readGroupTasks,
    openSentSession,
    copySelectedSession,
    move,
    clearArchived,
    beginRename,
    cancelRename,
    saveTitle,
    update,
    sendMessage,
  }
}
