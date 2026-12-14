import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { effectScope, ref } from 'vue'

const api = vi.hoisted(() => ({
  listMobilePcs: vi.fn(), listMobileGraphs: vi.fn(), listGraphProfiles: vi.fn(),
  listMobileNodes: vi.fn(), loadGraph: vi.fn(), listProviders: vi.fn(), listTools: vi.fn(), listNodes: vi.fn(),
  getMobileProjectEntry: vi.fn(),
  saveGraph: vi.fn(), setStartupGraphConfig: vi.fn(), listAgentProfiles: vi.fn(), createNodeInstance: vi.fn(), updateNodeInstanceConfig: vi.fn(),
}))
vi.mock('../src/api', async (original) => ({ ...await original<typeof import('../src/api')>(), ...api }))
vi.mock('vue', async (original) => ({ ...await original<typeof import('vue')>(), onBeforeUnmount: vi.fn() }))
vi.mock('../src/composables/useGlobalState', () => ({ useGlobalState: () => ({ nodeTriggerInputs: ref({}) }) }))

import { useMobileWorkspace } from '../src/mobile/useMobileWorkspace'
import type { MobileGraph } from '../src/api'

beforeEach(() => {
  vi.clearAllMocks()
  api.listMobilePcs.mockResolvedValue([{ id: 'local', name: 'Selected device' }])
  api.listMobileGraphs.mockResolvedValue([{ id: 'runtime', graphs: [] }])
  api.listGraphProfiles.mockResolvedValue([])
})
afterEach(() => vi.unstubAllGlobals())

describe('mobile workspace entry', () => {
  it('opens the selected cloud device graph list without another PC selection', async () => {
    const workspace = useMobileWorkspace({ initialPcId: 'local' })
    await workspace.loadPcs()
    expect(workspace.view.value).toBe('graphs')
    expect(workspace.selectedPc.value?.id).toBe('local')
    expect(api.listMobileGraphs).toHaveBeenCalledExactlyOnceWith('local')
    expect(workspace.loading.value).toBe(false)
    expect(workspace.error.value).toBe('')
  })
  it('keeps the existing PC chooser for direct mobile access', async () => {
    const workspace = useMobileWorkspace()
    await workspace.loadPcs()
    expect(workspace.view.value).toBe('pcs')
    expect(api.listMobileGraphs).not.toHaveBeenCalled()
  })
  it('reports a missing device without silently selecting another one', async () => {
    api.listMobilePcs.mockResolvedValue([{ id: 'other', name: 'Other device' }])
    const workspace = useMobileWorkspace({ initialPcId: 'local' })
    await workspace.loadPcs()
    expect(workspace.error.value).toContain('PC not found: local')
    expect(api.listMobileGraphs).not.toHaveBeenCalled()
    expect(workspace.loading.value).toBe(false)
  })

  it('creates an independent project from the directory without replacing the open project', async () => {
    const folder = 'C:/Projects/work'
    api.listAgentProfiles.mockResolvedValue([{ id: 'Agent', node_type_id: 'agent_node', fields: {} }])
    api.updateNodeInstanceConfig.mockResolvedValue({ after: { working_path: folder } })
    api.saveGraph.mockImplementation(async (id, { name }) => ({ id, name }))
    api.setStartupGraphConfig.mockResolvedValue({})
    const workspace = useMobileWorkspace({ initialPcId: 'local' })
    await workspace.loadPcs()
    const existing = { id: 'work', name: 'work', output_routes: {} }
    workspace.graphConfig.value = existing

    await workspace.createProject(existing.name, folder)

    const [id] = api.saveGraph.mock.calls[0]!
    expect(id).not.toBe(existing.id)
    expect(api.createNodeInstance).toHaveBeenCalledExactlyOnceWith('Agent', 'agent_node', 'Agent', id)
    expect(api.saveGraph).toHaveBeenCalledExactlyOnceWith(id,
      { id, name: existing.name, working_path: folder, nodes: [], output_routes: {} },
      { saveReason: 'new_project_with_agent' })
    expect(workspace.graphConfig.value).toEqual(existing)
  })

  it.each([true, false])('opens an explicit session and returns to the list on agent tap (ownerFeatures=%s)', async (ownerFeatures) => {
    const instance = { id: 'runtime', name: 'Runtime', path: '' }
    const graph = { id: 'work', name: 'Work', display_name: 'Work', instance_id: 'runtime', instance_name: 'Runtime', instance_path: '' }
    const node = { id: 'agent', name: 'Agent', graph_id: graph.id, type_id: 'agent_node', state: 'idle', node_event_seq: 0 }
    api.listMobileGraphs.mockResolvedValue([{ ...instance, graphs: [graph] }])
    api.listMobileNodes.mockResolvedValue([node])
    api.loadGraph.mockResolvedValue({ id: graph.id, name: graph.name, output_routes: {} })
    for (const mock of [api.listProviders, api.listTools, api.listNodes]) mock.mockResolvedValue([])
    vi.stubGlobal('window', { setTimeout, clearTimeout })
    const scope = effectScope()
    const workspace = scope.run(() => useMobileWorkspace({ initialPcId: 'local', ownerFeatures }))!
    try {
      await workspace.loadPcs()
      await workspace.openGraphNode('work', 'agent', 'background-session')
      expect(workspace.view.value).toBe('sessions')
      expect(workspace.selectedGraph.value?.id).toBe('work')
      expect(workspace.selectedNode.value?.id).toBe('agent')
      expect(workspace.sessionRequest.value).toEqual({ id: 'background-session' })
      await workspace.selectNode(node)
      const listRequest = workspace.sessionRequest.value
      expect(listRequest).toEqual({ id: null })
      await workspace.selectNode(node)
      expect(workspace.sessionRequest.value).not.toBe(listRequest)
      expect(workspace.sessionRequest.value).toEqual({ id: null })
    } finally {
      workspace.suspendConnection()
      scope.stop()
    }
  })

  it('opens a project directly at its newest session and keeps the agent list for projects with no conversation', async () => {
    const graph: MobileGraph = {
      id: 'work', name: 'Work', instance_id: 'runtime', instance_name: 'Runtime', instance_path: '',
      private: false, visibility_editable: true, folder_openable: false,
    }
    const node = { id: 'agent', name: 'Agent', graph_id: graph.id, type_id: 'agent_node', state: 'idle' }
    api.listMobileGraphs.mockResolvedValue([{ id: 'runtime', graphs: [graph] }])
    api.getMobileProjectEntry.mockResolvedValueOnce({ nodes: [node], conversation: { node_id: node.id, session_id: 'recent' } })
      .mockResolvedValueOnce({ nodes: [node], conversation: null })
    vi.stubGlobal('window', { setTimeout, clearTimeout })
    const scope = effectScope()
    const workspace = scope.run(() => useMobileWorkspace({ initialPcId: 'local' }))!
    try {
      await workspace.loadPcs()
      await workspace.openProject(graph)
      expect(workspace.view.value).toBe('sessions')
      expect(workspace.selectedNode.value?.id).toBe(node.id)
      expect(workspace.sessionRequest.value).toEqual({ id: 'recent' })

      await workspace.openProject(graph)
      expect(workspace.view.value).toBe('nodes')
      expect(workspace.selectedNode.value).toBeNull()
      expect(workspace.sessionRequest.value).toBeUndefined()
    } finally {
      workspace.suspendConnection()
      scope.stop()
    }
  })
})
