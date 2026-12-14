import { afterEach, beforeEach, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({ getNodeInstanceMemory: vi.fn(), getNodeInstanceLive: vi.fn() }))
const events = vi.hoisted(() => ({ listener: null as null | ((payload: Record<string, unknown>) => void) }))
vi.mock('../src/api', async original => ({ ...await original<typeof import('../src/api')>(), ...api }))
vi.mock('../src/composables/useNodeUnread', () => ({ useNodeUnread: () => ({ receipt: () => '' }) }))
vi.mock('../src/nodeOpenDiagnostics', async original => ({
  ...await original<typeof import('../src/nodeOpenDiagnostics')>(), nodeOpenMarker: () => undefined,
}))
vi.mock('../src/composables/useAppEventStream', () => ({
  subscribeAppEvents: (listener: typeof events.listener) => {
    events.listener = listener
    return () => { events.listener = null }
  },
}))

import { useGlobalState } from '../src/composables/useGlobalState'
import { useMemory } from '../src/composables/useMemory'

let memory: ReturnType<typeof useMemory>
const state = useGlobalState()
const userMessage = { id: 'user-1', role: 'user', parts: [{ type: 'text', text: 'Please help' }] }

beforeEach(async () => {
  vi.useFakeTimers()
  vi.stubGlobal('window', { setTimeout, clearTimeout })
  vi.clearAllMocks()
  state.currentGraphId.value = 'work'
  state.selectedNodeId.value = 'node'
  state.memoryMode.value = 'agent'
  api.getNodeInstanceMemory.mockResolvedValue({ messages: [], text: '', live_version: 0 })
  api.getNodeInstanceLive.mockResolvedValue({ live_version: 0 })
  memory = useMemory()
  memory.beginAgentSelection()
  await vi.advanceTimersByTimeAsync(1000)
  expect(state.memoryMessages.value).toEqual([])
})

afterEach(() => {
  memory.stopLoading()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it('loads a committed user message after the admission refresh missed it, without an AI event', async () => {
  api.getNodeInstanceMemory.mockResolvedValue({ messages: [userMessage], text: '', live_version: 0 })
  events.listener?.({ event: 'node_input_committed', graph_id: 'work', node_instance_id: 'node', message_id: 'user-1' })
  await vi.advanceTimersByTimeAsync(100)
  expect(state.memoryMessages.value).toEqual([userMessage])
  expect(state.memoryLiveMessage.value).toBe('')
})

it('ignores delivery notifications for a different node', async () => {
  api.getNodeInstanceMemory.mockClear()
  events.listener?.({ event: 'node_input_committed', graph_id: 'work', node_instance_id: 'other' })
  await vi.advanceTimersByTimeAsync(1000)
  expect(api.getNodeInstanceMemory).not.toHaveBeenCalled()
  expect(state.memoryMessages.value).toEqual([])
})

it('refreshes again when delivery commits during an older history request', async () => {
  let finishOldRead!: (value: unknown) => void
  api.getNodeInstanceMemory.mockImplementationOnce(() => new Promise(resolve => { finishOldRead = resolve }))
  events.listener?.({ event: 'node_progress_updated', graph_id: 'work', node_instance_id: 'node' })
  await vi.advanceTimersByTimeAsync(500)
  api.getNodeInstanceMemory.mockResolvedValue({ messages: [userMessage], text: '', live_version: 0 })
  events.listener?.({ event: 'node_input_committed', graph_id: 'work', node_instance_id: 'node' })
  finishOldRead({ messages: [], text: '', live_version: 0 })
  await vi.advanceTimersByTimeAsync(100)
  expect(state.memoryMessages.value).toEqual([userMessage])
})
