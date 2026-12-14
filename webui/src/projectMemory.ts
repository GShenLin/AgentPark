import { clearNodeInstanceMemory, listNodeInstanceConfigs } from './api'

export async function clearProjectMemory(graphId: string) {
  const configs = await listNodeInstanceConfigs(graphId, 0, 'board')
  const nodeIds = [...new Set(configs.node_ids ?? configs.nodes.map(node => node.node_id))]
  let clearedFiles = 0
  for (const nodeId of nodeIds) {
    const result = await clearNodeInstanceMemory(nodeId, graphId)
    clearedFiles += result.cleared_files ?? 0
  }
  return { nodeIds, clearedFiles }
}
