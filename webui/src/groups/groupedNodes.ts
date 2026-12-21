import type { AgentGroup } from './groupApi'

/** The persisted membership is authoritative in the conversation directory. */
export function groupedNodes<T extends { id: string }>(nodes: T[], groups: AgentGroup[]) {
  const byId = new Map(nodes.map(node => [node.id, node]))
  const groupedIds = new Set<string>()
  const sections: { id: string; group: AgentGroup | null; nodes: T[] }[] = []
  const defaultGroups = [...groups].sort((a, b) => {
    const ay = a.bounds?.y ?? Number.POSITIVE_INFINITY
    const by = b.bounds?.y ?? Number.POSITIVE_INFINITY
    const ax = a.bounds?.x ?? Number.POSITIVE_INFINITY
    const bx = b.bounds?.x ?? Number.POSITIVE_INFINITY
    return ay - by || ax - bx || a.created_at.localeCompare(b.created_at)
  })
  for (const group of defaultGroups) {
    const members: T[] = []
    for (const member of group.members) {
      const node = byId.get(member.node_id)
      if (node) { members.push(node); groupedIds.add(member.node_id) }
    }
    members.sort((a, b) => Number(b.id === group.leader_id) - Number(a.id === group.leader_id))
    sections.push({ id: group.id, group, nodes: members })
  }
  const ungrouped = nodes.filter(node => !groupedIds.has(node.id))
  if (ungrouped.length) sections.push({ id: 'ungrouped', group: null, nodes: ungrouped })
  return sections
}
