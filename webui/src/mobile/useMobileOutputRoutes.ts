import type { Ref } from 'vue'
import { loadGraph, saveGraph, type GraphConfig, type GraphOutputRoutes, type MobileGraph, type MobileNode } from '../api'
import { normalizePortCount } from '../components/agent-board/boardModel'
import {
  buildOutputRoutes,
  flattenOutputRoutes,
  normalizeGraphConfig,
  portIndex,
  routeKey,
  type MobileOutputRouteRow,
} from './mobileOutputRoutes'

export function useMobileOutputRoutes(options: {
  selectedGraph: Ref<MobileGraph | null>
  selectedNode: Ref<MobileNode | null>
  nodes: Ref<MobileNode[]>
  graphConfig: Ref<GraphConfig | null>
  refreshGraphConfig: () => Promise<void>
  logMobileGraphEvent: (event: string, payload?: Record<string, unknown>) => void
}) {
  const { selectedGraph, selectedNode, nodes, graphConfig, refreshGraphConfig, logMobileGraphEvent } = options

  function outputRoutesForNode(sourceNodeId: string) {
    return flattenOutputRoutes(graphConfig.value?.output_routes || {}, sourceNodeId)
  }

  async function persistOutputRoutes(nextRoutes: GraphOutputRoutes, saveReason: string) {
    const graphId = String(selectedGraph.value?.id || '').trim()
    if (!graphId) throw new Error('Graph selection is required')
    const graph = graphConfig.value || normalizeGraphConfig(await loadGraph(graphId))
    const next = normalizeGraphConfig({ ...graph, output_routes: nextRoutes })
    await saveGraph(graphId, next, { saveReason })
    graphConfig.value = next
    logMobileGraphEvent('graph_save_api', {
      reason: saveReason,
      output_routes_count: Object.keys(next.output_routes || {}).length,
    })
  }

  async function addSelectedNodeOutputRoute() {
    const sourceNodeId = String(selectedNode.value?.id || '').trim()
    if (!sourceNodeId) throw new Error('Agent selection is required')
    if (!graphConfig.value) await refreshGraphConfig()
    const targetNodes = nodes.value.filter((node) => node.id !== sourceNodeId)
    if (!targetNodes.length) throw new Error('Create another agent before adding an output route.')

    const outputCount = normalizePortCount(selectedNode.value?.output_num)
    const existing = outputRoutesForNode(sourceNodeId)
    const existingKeys = new Set(existing.map(routeKey))
    for (let outputIndex = 0; outputIndex < outputCount; outputIndex += 1) {
      for (const targetNode of targetNodes) {
        const targetNodeId = String(targetNode.id || '').trim()
        if (!targetNodeId) continue
        const inputCount = normalizePortCount(targetNode.input_num)
        for (let inputIndex = 0; inputIndex < inputCount; inputIndex += 1) {
          const candidate = { outputIndex, targetNodeId, inputIndex }
          if (existingKeys.has(routeKey(candidate))) continue
          const nextRoutes = buildOutputRoutes(
            sourceNodeId,
            [...existing, { id: '', ...candidate }],
            graphConfig.value?.output_routes || {},
          )
          await persistOutputRoutes(nextRoutes, 'mobile_add_output_route')
          return
        }
      }
    }
    throw new Error('All available output routes already exist.')
  }

  async function updateSelectedNodeOutputRoute(
    routeId: string,
    patch: { outputIndex?: number; targetNodeId?: string; inputIndex?: number },
  ) {
    const sourceNodeId = String(selectedNode.value?.id || '').trim()
    if (!sourceNodeId) throw new Error('Agent selection is required')
    if (!graphConfig.value) await refreshGraphConfig()
    const rows = outputRoutesForNode(sourceNodeId)
    const index = rows.findIndex((row) => row.id === routeId)
    const existing = rows[index]
    if (index < 0 || !existing) return
    const nextRow: MobileOutputRouteRow = {
      ...existing,
      outputIndex: patch.outputIndex == null ? existing.outputIndex : portIndex(patch.outputIndex, 0),
      targetNodeId: patch.targetNodeId == null ? existing.targetNodeId : String(patch.targetNodeId || '').trim(),
      inputIndex: patch.inputIndex == null ? existing.inputIndex : portIndex(patch.inputIndex, 0),
    }
    if (!nextRow.targetNodeId || nextRow.targetNodeId === sourceNodeId) return
    const duplicate = rows.some((row) => row.id !== routeId && routeKey(row) === routeKey(nextRow))
    if (duplicate) throw new Error('Output route already exists.')
    rows.splice(index, 1, nextRow)
    const nextRoutes = buildOutputRoutes(sourceNodeId, rows, graphConfig.value?.output_routes || {})
    await persistOutputRoutes(nextRoutes, 'mobile_update_output_route')
  }

  async function removeSelectedNodeOutputRoute(routeId: string) {
    const sourceNodeId = String(selectedNode.value?.id || '').trim()
    if (!sourceNodeId) throw new Error('Agent selection is required')
    if (!graphConfig.value) await refreshGraphConfig()
    const rows = outputRoutesForNode(sourceNodeId).filter((row) => row.id !== routeId)
    const nextRoutes = buildOutputRoutes(sourceNodeId, rows, graphConfig.value?.output_routes || {})
    await persistOutputRoutes(nextRoutes, 'mobile_remove_output_route')
  }

  return {
    addSelectedNodeOutputRoute,
    updateSelectedNodeOutputRoute,
    removeSelectedNodeOutputRoute,
  }
}
