import { describe, expect, it } from 'vitest'
import { ref } from 'vue'
import { renameBoardNodeDisplayName } from '../src/components/agent-board/boardNodeIdentity'
import { createNodeCardFromConfig } from '../src/components/agent-board/boardModel'
import type { GraphConfig, MobileNode, NodeInstanceConfig } from '../src/api'
import { renameMobileNodeDisplayName } from '../src/mobile/mobileNodeIdentity'
import { createUniqueNodeId, normalizeNodeId } from '../src/nodeId'

describe('node id', () => {
  it('preserves Chinese names and replaces only Windows-invalid path characters', () => {
    expect(normalizeNodeId(' 收盘决策_DeepSeek ')).toBe('收盘决策_DeepSeek')
    expect(normalizeNodeId('节点:一/二?')).toBe('节点_一_二_')
  })

  it('creates deterministic unique ids and can exclude the renamed node id', () => {
    expect(createUniqueNodeId('节点', ['节点', '节点1', '节点2'])).toBe('节点3')
    expect(createUniqueNodeId('节点', ['节点', '节点1'], '节点')).toBe('节点')
  })
})

describe('mobile node display rename', () => {
  const oldNode: MobileNode = {
    id: 'Agent',
    name: '旧显示名',
    type_id: 'agent_node',
    graph_id: 'default',
  }
  const config: NodeInstanceConfig = {
    node_id: 'Agent',
    DisplayName: '旧显示名',
    type_id: 'agent_node',
    graph_id: 'default',
  }
  const graph: GraphConfig = {
    id: 'default',
    name: 'default',
    nodes: [
      {
        id: 'Agent',
        typeId: 'agent_node',
        name: '旧显示名',
        ui: { grid_x: 0, grid_y: 0 },
      },
      {
        id: 'Target',
        typeId: 'agent_node',
        name: 'Target',
        ui: { grid_x: 1, grid_y: 0 },
      },
    ],
    node_notes: { Agent: 'note' },
    output_routes: {
      Agent: [{ output_index: 0, targets: [{ node_id: 'Target', input_index: 0 }] }],
      Target: [{ output_index: 0, targets: [{ node_id: 'Agent', input_index: 0 }] }],
    },
  }

  it('changes only the displayed name and keeps notes and route references', () => {
    const result = renameMobileNodeDisplayName({
      nodes: [oldNode], selectedNode: oldNode, nodeConfigs: { Agent: config }, graphConfig: graph,
    }, 'Agent', 'Target / Display?')
    expect(result.nodes[0]).toMatchObject({ id: 'Agent', name: 'Target / Display?' })
    expect(result.selectedNode).toMatchObject({ id: 'Agent', name: 'Target / Display?' })
    expect(result.nodeConfigs.Agent).toMatchObject({ node_id: 'Agent', DisplayName: 'Target / Display?' })
    expect(result.graphConfig?.nodes[0]).toMatchObject({ id: 'Agent', name: 'Target / Display?' })
    expect(result.graphConfig?.node_notes).toBe(graph.node_notes)
    expect(result.graphConfig?.output_routes).toBe(graph.output_routes)
    expect(oldNode.name).toBe(config.DisplayName)
  })
})

it('desktop display rename keeps card and config identity, including duplicate display names', () => {
  const config: NodeInstanceConfig = { node_id: 'Copy1', type_id: 'agent_node', DisplayName: 'Source' }
  const nodes = ref([createNodeCardFromConfig(config, { grid_x: 0, grid_y: 0 })])
  const card = nodes.value[0]
  const configs = ref({ Copy1: config })
  renameBoardNodeDisplayName({ nodeId: 'Copy1', displayName: 'Source / Name?', nodes, nodeConfigs: configs })
  expect(nodes.value[0]).toBe(card)
  expect(card?.id).toBe('Copy1')
  expect(card?.name).toBe('Source / Name?')
  expect(Object.keys(configs.value)).toEqual(['Copy1'])
  expect(configs.value.Copy1).toMatchObject({ node_id: 'Copy1', DisplayName: 'Source / Name?' })
  expect(createNodeCardFromConfig(configs.value.Copy1, { grid_x: 0, grid_y: 0 }).name).toBe('Source / Name?')
})
