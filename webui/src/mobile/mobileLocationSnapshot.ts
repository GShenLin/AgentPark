import { t } from '../i18n'
import { supportsNodeSessions } from '../nodeSessionSupport'
import { getMobileNodeConversation, getMobileProjectEntry, listMobileGraphs, listMobileNodes, listMobilePcs } from '../api'

/** Load a destination without visiting or mutating any intermediate page. */
export async function loadMobileLocationSnapshot(pcId: string, graphId?: string, nodeId?: string,
  isCurrent = () => true, openLatest = false, resumeNodeChat = false) {
  function check() { if (!isCurrent()) throw new DOMException('Location restoration cancelled.', 'AbortError') }
  if (nodeId && !graphId) throw new Error(t('nodeUi.locationMissingGraph'))
  const [pcs, graphs] = await Promise.all([listMobilePcs(), listMobileGraphs(pcId)])
  check()
  const pc = pcs.find(item => item.id === pcId)
  if (!pc) throw new Error(t('nodeUi.locationMissingDevice', { id: pcId }))
  const graph = graphId ? graphs.flatMap(item => item.graphs).find(item => item.id === graphId) : null
  if (graphId && !graph) throw new Error(t('nodeUi.locationMissingGraphId', { id: graphId }))
  const entry = graph && openLatest ? await getMobileProjectEntry(pcId, graph.id) : null
  const nodes = entry?.nodes ?? (graph ? await listMobileNodes(pcId, graph.id) : [])
  check()
  const targetNodeId = entry?.conversation?.node_id ?? nodeId
  const node = targetNodeId ? nodes.find(item => item.id === targetNodeId) : null
  if (targetNodeId && !node) throw new Error(t('nodeUi.locationMissingNode', { id: targetNodeId }))
  const conversation = node && graph && (resumeNodeChat || !supportsNodeSessions(node.type_id))
    ? await getMobileNodeConversation(pcId, graph.id, node.id, 'conversation') : null
  check()
  return { pcs, pc, graphs, graph: graph || null, nodes, node: node || null, conversation,
    sessionId: entry?.conversation?.session_id ?? undefined }
}
