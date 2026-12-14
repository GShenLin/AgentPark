import { computed, onScopeDispose, ref, watch, type Ref } from 'vue'
import { listMobileNodes, renameNodeInstance, type GraphInfo, type MobileNode } from '../api'
import type { NodeCard } from '../components/agent-board/context'
import { subscribeAppEvents } from './useAppEventStream'

export function useDesktopNodeDirectory(
  projects: Ref<GraphInfo[]>, currentId: Ref<string | null>, activeNodes: Ref<NodeCard[]>,
) {
  const structureEvents = new Set(['graph_save_api', 'graph_changed', 'node_renamed', 'node_deleted'])
  const otherNodes = ref<Record<string, MobileNode[]>>({})
  const directoryError = ref('')
  let generation = 0
  let pending: ReturnType<typeof setTimeout> | undefined

  async function refresh() {
    const version = ++generation
    const ids = projects.value.map(project => project.id).filter(id => id !== currentId.value)
    const reports = await Promise.allSettled(ids.map(id => listMobileNodes('local', id)))
    if (version !== generation) return
    const matching: Record<string, MobileNode[]> = {}
    const failures: string[] = []
    reports.forEach((report, index) => {
      const id = ids[index]!
      if (report.status === 'fulfilled') matching[id] = report.value
      else {
        if (otherNodes.value[id]) matching[id] = otherNodes.value[id]
        failures.push(`${id}: ${String(report.reason)}`)
      }
    })
    otherNodes.value = matching
    directoryError.value = failures.join('\n')
  }

  watch([projects, currentId], () => void refresh(), { immediate: true })
  const unsubscribe = subscribeAppEvents(event => {
    if (event.event !== 'stream_gap' && (!structureEvents.has(String(event.event)) || event.graph_id === currentId.value)) return
    clearTimeout(pending)
    pending = setTimeout(() => void refresh(), 200)
  })
  onScopeDispose(() => {
    generation += 1
    clearTimeout(pending)
    unsubscribe()
  })

  const directoryNodes = computed(() => ({
    ...otherNodes.value,
    ...(currentId.value ? {
      [currentId.value]: activeNodes.value.map(node => ({ id: node.id, name: node.name })),
    } : {}),
  }))

  async function renameOtherNode(graphId: string, nodeId: string, name: string) {
    const result = await renameNodeInstance(nodeId, graphId, name.trim())
    const existing = otherNodes.value[graphId]
    if (existing) {
      otherNodes.value = {
        ...otherNodes.value,
        [graphId]: existing.map(node => node.id === nodeId ? { ...node, name: result.DisplayName } : node),
      }
    }
    await refresh()
  }

  return { directoryNodes, directoryError, renameOtherNode, refresh }
}
