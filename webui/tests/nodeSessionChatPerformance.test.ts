import { readFileSync } from 'node:fs'
import { effectScope } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { readSessionHistory, readSessionLive, type SessionLive } from '../src/nodeSessionsApi'
import { useNodeSessionChat } from '../src/composables/useNodeSessionChat'

const events = vi.hoisted(() => new Set<(event: Record<string, unknown>) => void>())
vi.mock('../src/composables/useAppEventStream', () => ({
  subscribeAppEvents: (listener: (event: Record<string, unknown>) => void) => {
    events.add(listener)
    return () => events.delete(listener)
  },
}))
vi.mock('../src/nodeSessionsApi', () => ({ readSessionLive: vi.fn(), readSessionHistory: vi.fn() }))

const chat = readFileSync(new URL('../src/components/NodeSessionChat.vue', import.meta.url), 'utf8')
const composable = readFileSync(new URL('../src/composables/useNodeSessionChat.ts', import.meta.url), 'utf8')

describe('large node session input performance', () => {
  it('keeps immutable history shallow and skips the feed when only the draft changes', () => {
    expect(composable).toContain('const messages = shallowRef<MessageEnvelope[]>([])')
    expect(chat).toContain('<ConversationHistoryFeed v-memo="[messages, activeLive, responseState, loading, problem, active, isBranchDisabled, branchTitle]"')
  })

  it('wakes on its own session events and shows first text before history finishes', async () => {
    const target = { graphId: 'default', nodeId: 'Agent21' }
    const idle = { active_turn_id: '', history_version: 'old', live_message: '', unread_completion_id: null } as SessionLive
    const streaming = { ...idle, active_turn_id: 'turn', history_version: 'new', live_message: 'first' }
    vi.mocked(readSessionLive).mockReset().mockResolvedValueOnce(idle).mockResolvedValueOnce(streaming)
    vi.mocked(readSessionHistory).mockReset().mockResolvedValueOnce([]).mockImplementationOnce(() => new Promise(() => {}))
    const scope = effectScope()
    const chatState = scope.run(() => useNodeSessionChat(target, 'session', vi.fn()))!
    const notify = (sessionId: string) => events.forEach(listener => listener({
      event: 'node_session_enqueued', graph_id: target.graphId, node_instance_id: target.nodeId, session_id: sessionId,
    }))
    try {
      await vi.waitFor(() => expect(chatState.loading.value).toBe(false))
      notify('unrelated')
      expect(readSessionLive).toHaveBeenCalledTimes(1)
      notify('session')
      await vi.waitFor(() => expect(chatState.live.value?.live_message).toBe('first'))
      expect(readSessionHistory).toHaveBeenCalledTimes(2)
    } finally {
      scope.stop()
    }
  })
})
