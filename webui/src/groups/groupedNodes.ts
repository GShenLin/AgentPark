import type { AgentGroup } from './groupApi'

/** The persisted membership is authoritative in the conversation directory. */
export function groupedNodes<T extends { id: string }>(nodes: T[], groups: AgentGroup[]) {
  const remaining = new Map(nodes.map(node => [node.id, node]))
  const sections: { id: string; group: AgentGroup | null; nodes: T[] }[] = []
  const defaultGroups = [...groups].sort((a, b) => a.bounds.y - b.bounds.y || a.bounds.x - b.bounds.x)
  for (const group of defaultGroups) {
    const members: T[] = []
    for (const member of group.members) {
      const node = remaining.get(member.node_id)
      if (node) { members.push(node); remaining.delete(member.node_id) }
    }
    members.sort((a, b) => Number(b.id === group.leader_id) - Number(a.id === group.leader_id))
    sections.push({ id: group.id, group, nodes: members })
  }
  if (remaining.size) sections.push({ id: 'ungrouped', group: null, nodes: [...remaining.values()] })
  return sections
}
