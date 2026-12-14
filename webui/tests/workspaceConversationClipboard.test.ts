import { createSSRApp, h, ref } from 'vue'
import { renderToString } from '@vue/server-renderer'
import { expect, it, vi } from 'vitest'
import { AgentBoardKey, type AgentBoardContext, type ConversationSessionRequest } from '../src/components/agent-board/context'
import WorkspaceConversationContent from '../src/components/WorkspaceConversationContent.vue'
import { useWorkAlertPresence } from '../src/workAlertNodeWindow'

vi.mock('../src/workAlertNodeWindow', () => ({ useWorkAlertPresence: vi.fn() }))
vi.mock('../src/composables/useGlobalState', () => ({
  useGlobalState: () => ({ selectedNodeId: ref('agent'), currentGraphId: ref('graph'), memoryMode: ref('agent') }),
}))
vi.mock('../src/components/MemoryPanel.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/NodeSessionsPanel.vue', () => ({ default: {
  props: { windowPaste: Boolean, sessionRequest: Object },
  render() { return h('div', { 'data-session-paste': String(this.windowPaste), 'data-session-request': this.sessionRequest?.id }) },
} }))
vi.mock('../src/components/agent-board/NodeInputDock.vue', () => ({ default: {
  props: { windowPaste: Boolean },
  render() { return h('div', { 'data-dock-paste': String(this.windowPaste) }) },
} }))

async function render(floating: boolean, sessionsEnabled: boolean, request?: ConversationSessionRequest) {
  const app = createSSRApp({ render: () => h(WorkspaceConversationContent, {
    floating, sessionsEnabled, graphs: [], graphProfiles: [],
  }) })
  app.provide(AgentBoardKey, {
    nodes: ref([{ id: 'agent', typeId: 'agent_node' }]), conversationSessionRequest: ref(request ?? null),
  } as unknown as AgentBoardContext)
  return renderToString(app)
}

it('enables unfocused paste for the open local session, with no second composer', async () => {
  const html = await render(true, true)
  expect(html).toContain('data-session-paste="true"')
  expect(html).not.toContain('data-dock-paste')
})

it('passes the notification session only to its matching graph and node', async () => {
  const request = { graphId: 'graph', nodeId: 'agent', id: 'background-session' }
  expect(await render(true, true, request)).toContain('data-session-request="background-session"')
  expect(await render(true, true, { ...request, graphId: 'other' })).not.toContain('data-session-request')
  expect(await render(true, true, { ...request, nodeId: 'other' })).not.toContain('data-session-request')
  expect(await render(true, false, request)).not.toContain('data-dock-paste')
})

it('enables unfocused paste for the open legacy/remote conversation', async () => {
  expect(await render(true, false)).toContain('data-dock-paste="true"')
})

it.each([true, false])('does not let a hidden conversation claim Board paste (local=%s)', async local => {
  const html = await render(false, local)
  expect(html).not.toContain('data-session-paste')
  expect(html).toContain('data-dock-paste="false"')
})

it.each([true, false])('reports a selected node only when its conversation is open (open=%s)', async open => {
  // Read the target during setup while the captured workspace state is active.
  const reported = vi.fn()
  vi.mocked(useWorkAlertPresence).mockImplementationOnce(getTarget => { reported(getTarget()) })
  await render(open, true)
  expect(reported).toHaveBeenCalledExactlyOnceWith(open ? { graphId: 'graph', nodeId: 'agent', sessionId: null } : null)
})
