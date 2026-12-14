import { getActiveApiBase, requestApiJson } from './api'

export type NodeInstancePath = {
  node_id: string
  graph_id: string
  path: string
}

export async function getNodeInstancePath(nodeId: string, graphId: string): Promise<NodeInstancePath> {
  return requestApiJson(
    getActiveApiBase(),
    `/api/nodes/instances/${encodeURIComponent(nodeId)}/path?graph_id=${encodeURIComponent(graphId)}`,
  )
}
