import type { Ref } from 'vue'
import type { NodeInstanceConfig, NodeInstanceState } from '../../api'
import type { NodeCard, NodeRunState } from './context'

export function renameBoardNodeDisplayName(options: {
  nodeId: string
  displayName: string
  nodes: Ref<NodeCard[]>
  nodeConfigs: Ref<Record<string, NodeInstanceConfig>>
}) {
  const node = options.nodes.value.find((item) => item.id === options.nodeId)
  if (node) node.name = options.displayName
  const config = options.nodeConfigs.value[options.nodeId]
  if (config) {
    options.nodeConfigs.value = {
      ...options.nodeConfigs.value,
      [options.nodeId]: { ...config, DisplayName: options.displayName },
    }
  }
}

export function removeBoardNodeRuntimeState(options: {
  nodeId: string
  nodeStates: Ref<Record<string, NodeInstanceState>>
  nodeDonePulse: Ref<Record<string, number>>
  nodeRuns: Ref<Record<string, NodeRunState>>
}) {
  const nextStates = { ...options.nodeStates.value }
  delete nextStates[options.nodeId]
  options.nodeStates.value = nextStates

  const nextDone = { ...options.nodeDonePulse.value }
  delete nextDone[options.nodeId]
  options.nodeDonePulse.value = nextDone

  options.nodeRuns.value = Object.fromEntries(
    Object.entries(options.nodeRuns.value).filter(([, run]) => run.nodeId !== options.nodeId),
  )
}
