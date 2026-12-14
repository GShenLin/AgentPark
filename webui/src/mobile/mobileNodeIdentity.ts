import type { GraphConfig, MobileNode, NodeInstanceConfig } from '../api'

export type MobileNodeIdentityState = {
  nodes: MobileNode[]
  selectedNode: MobileNode | null
  nodeConfigs: Record<string, NodeInstanceConfig>
  graphConfig: GraphConfig | null
}

export function renameMobileNodeDisplayName(
  state: MobileNodeIdentityState,
  nodeId: string,
  displayName: string,
): MobileNodeIdentityState {
  const rename = (node: MobileNode) => node.id === nodeId ? { ...node, name: displayName } : node
  const config = state.nodeConfigs[nodeId]
  return {
    nodes: state.nodes.map(rename),
    selectedNode: state.selectedNode ? rename(state.selectedNode) : null,
    nodeConfigs: config ? {
      ...state.nodeConfigs,
      [nodeId]: { ...config, DisplayName: displayName },
    } : state.nodeConfigs,
    graphConfig: state.graphConfig ? {
      ...state.graphConfig,
      nodes: state.graphConfig.nodes.map(node => node.id === nodeId ? { ...node, name: displayName } : node),
    } : null,
  }
}
