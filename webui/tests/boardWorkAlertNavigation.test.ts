import { createRenderer, defineComponent, h, ref } from 'vue'
import { afterEach, expect, it, vi } from 'vitest'
import { useAgentBoard } from '../src/components/agent-board/useAgentBoard'
import { useGlobalState } from '../src/composables/useGlobalState'
import { listNodeInstanceConfigs, startGraphRunner } from '../src/api'

vi.mock('../src/api', async original => ({
  ...await original<typeof import('../src/api')>(),
  startGraphRunner: vi.fn(), listNodeInstanceConfigs: vi.fn(),
}))
vi.mock('../src/nodeOpenDiagnostics', async original => ({
  ...await original<typeof import('../src/nodeOpenDiagnostics')>(), beginNodeOpenTrace: vi.fn(),
}))
vi.mock('../src/groups/groupApi', () => ({ groupApi: { list: vi.fn(async () => ({ groups: [] })) } }))

const renderer = createRenderer<object, object>({
  createElement: () => ({}), createText: () => ({}), createComment: () => ({}),
  insert() {}, remove() {}, setText() {}, setElementText() {}, patchProp() {},
  parentNode: () => null, nextSibling: () => null,
})
afterEach(() => vi.unstubAllGlobals())

it('opens the session from a pending notification when the board initializes', async () => {
  vi.stubGlobal('window', new EventTarget())
  vi.mocked(startGraphRunner).mockResolvedValue({ ok: true, graph_id: 'work' })
  vi.mocked(listNodeInstanceConfigs).mockResolvedValue({ nodes: [
    { node_id: 'agent', graph_id: 'work', type_id: 'agent_node', state: 'idle', name: 'Agent', node_event_seq: 0, ui: { grid_x: 1, grid_y: 2 } },
  ] })
  const state = useGlobalState()
  const ready = ref(false)
  const onNodeConversationOpened = vi.fn()
  let board!: ReturnType<typeof useAgentBoard>
  const app = renderer.createApp(defineComponent({ setup() {
    board = useAgentBoard({ ready, initialNodes: [], clipboardShortcuts: false, onNodeConversationOpened })
    return () => h('div')
  } }))
  app.mount({})
  try {
    state.currentGraphId.value = 'work'
    state.graphLoadRequest.value = { id: 'work', name: 'Work', output_routes: {}, nodes: [] }
    state.graphNodeFocusRequest.value = { graphId: 'work', nodeId: 'agent', sessionId: 'background', nonce: 1 }
    ready.value = true
    await vi.waitFor(() => {
      expect(state.lastError.value).toBeNull()
      expect(board.conversationSessionRequest.value).toEqual({ graphId: 'work', nodeId: 'agent', id: 'background' })
    })
    expect(state.memoryMode.value).toBe('agent')
    expect(state.graphNodeFocusRequest.value).toBeNull()
    expect(onNodeConversationOpened).toHaveBeenCalledTimes(1)

    state.graphNodeFocusRequest.value = { graphId: 'work', nodeId: 'agent', sessionId: 'another', nonce: 2 }
    await vi.waitFor(() => expect(board.conversationSessionRequest.value?.id).toBe('another'))
    expect(onNodeConversationOpened).toHaveBeenCalledTimes(2)
    board.openGraphPanel()
    board.selectNode('agent')
    expect(board.conversationSessionRequest.value).toBeNull()
  } finally {
    app.unmount()
  }
})
