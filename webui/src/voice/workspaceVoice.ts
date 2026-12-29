import { computed, inject, ref, shallowReactive, type InjectionKey } from 'vue'
import { createVoiceRoom } from './useVoiceRoom'
import { createVoiceComposers } from './voiceComposer'

export type WorkspaceVoiceSession = {
  id: number
  graphId: string
  nodeId: string
  conversationId?: string
  room: ReturnType<typeof createVoiceRoom>
}

/** One registry per workspace/device. Navigation and layout changes only change views. */
export function createWorkspaceVoice() {
  const sessions = shallowReactive<WorkspaceVoiceSession[]>([])
  const expanded = ref(false)
  const outlets = shallowReactive<HTMLElement[]>([])
  const panelTarget = computed(() => outlets[outlets.length - 1])
  const composers = createVoiceComposers()
  let sequence = 0

  function matchesConversation(left?: string, right?: string) {
    return (left || 'default') === (right || 'default')
  }
  function find(graphId: string, nodeId: string, conversationId?: string) {
    return sessions.find(({ graphId: graph, nodeId: initialNode, conversationId: initialConversation, room }) => graph === graphId && room.active.value
      && (room.opened.value ? room.participants.value.some(p => p.node === nodeId && p.active && matchesConversation(p.conversationId, conversationId))
        : initialNode === nodeId && matchesConversation(initialConversation, conversationId)))
  }
  function status(graphId: string, nodeId: string, conversationId?: string): 'connecting' | 'connected' | null {
    const session = find(graphId, nodeId, conversationId)
    if (!session) return null
    return session.room.participants.value.some(p => p.node === nodeId && p.active && p.connected) ? 'connected' : 'connecting'
  }
  function start(graphId: string, nodeId: string, conversationId?: string) {
    expanded.value = true
    if (find(graphId, nodeId, conversationId)) return
    const room = createVoiceRoom()
    sessions.push({ id: ++sequence, graphId, nodeId, room, conversationId })
    // Start capture synchronously within the user's click, required on mobile browsers.
    void room.start(nodeId, conversationId)
  }
  function hangup(graphId: string, nodeId: string, conversationId?: string) { find(graphId, nodeId, conversationId)?.room.leave(nodeId) }
  function dismiss(id: number) {
    const index = sessions.findIndex(session => session.id === id)
    if (index < 0 || sessions[index]!.room.active.value) return
    sessions.splice(index, 1)
  }
  function stopAll() { for (const session of sessions) session.room.stop() }
  return { sessions, expanded, outlets, panelTarget, composers, status, start, hangup, dismiss, stopAll }
}

export type WorkspaceVoice = ReturnType<typeof createWorkspaceVoice>
export const workspaceVoiceKey: InjectionKey<WorkspaceVoice> = Symbol('workspaceVoice')
export function useWorkspaceVoice() {
  const workspace = inject(workspaceVoiceKey)
  if (!workspace) throw new Error('Workspace voice context not found')
  return workspace
}
