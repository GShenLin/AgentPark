import { afterEach, expect, test, vi } from 'vitest'
import { effectScope, nextTick } from 'vue'
import { readSessionHistory, readSessionLive, type SessionLive } from '../src/nodeSessionsApi'
import { useNodeSessionChat } from '../src/composables/useNodeSessionChat'

vi.mock('../src/composables/useAppEventStream', () => ({ subscribeAppEvents: vi.fn(() => vi.fn()) }))
vi.mock('../src/nodeSessionsApi', () => ({
  readSessionHistory: vi.fn(),
  readSessionLive: vi.fn(),
  stopSessionTurn: vi.fn(),
}))

afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.clearAllMocks()
})

const baseLive: SessionLive = {
  history_version: 'v1',
  unread_completion_id: null,
  active_turn_id: 'turn-1',
  node_state: 'working',
  live_message: 'stream text',
  thinking_message: '',
  activity_blocks: [],
}

test('ignores and logs live snapshots whose node_id or graph_id mismatches the requested target', async () => {
  vi.useFakeTimers()
  const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
  vi.mocked(readSessionLive)
    .mockResolvedValueOnce({ ...baseLive, graph_id: 'default', node_id: 'other-node', trace_id: 'trace-wrong-node' })
    .mockResolvedValueOnce({ ...baseLive, graph_id: 'other-graph', node_id: 'target-node', trace_id: 'trace-wrong-graph' })
    .mockResolvedValueOnce({ ...baseLive, graph_id: 'default', node_id: 'target-node', trace_id: 'trace-ok' })
  vi.mocked(readSessionHistory).mockResolvedValue([
    { id: 'm1', role: 'assistant', parts: [{ type: 'text', text: 'matched history' }] },
  ])

  const scope = effectScope()
  const chat = scope.run(() => useNodeSessionChat(
    { graphId: 'default', nodeId: 'target-node' },
    'default',
    vi.fn(),
  ))!

  try {
    await vi.waitFor(() => expect(consoleError).toHaveBeenCalledTimes(1))
    expect(chat.live.value).toBeNull()
    expect(readSessionHistory).not.toHaveBeenCalled()

    await vi.advanceTimersByTimeAsync(1100)
    await vi.waitFor(() => expect(consoleError).toHaveBeenCalledTimes(2))
    expect(chat.live.value).toBeNull()
    expect(readSessionHistory).not.toHaveBeenCalled()

    await vi.advanceTimersByTimeAsync(1100)
    await vi.waitFor(() => expect(chat.live.value?.trace_id).toBe('trace-ok'))
    await nextTick()
    expect(readSessionHistory).toHaveBeenCalledTimes(1)
    expect(chat.messages.value).toHaveLength(1)
  } finally {
    scope.stop()
  }
})
