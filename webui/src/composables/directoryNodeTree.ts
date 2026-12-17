import type { AgentGroup } from '../groups/groupApi'

export type DirectoryNodeTreeEntry<T extends { id: string }> =
  | { kind: 'node'; node: T }
  | { kind: 'group'; group: AgentGroup; leader: T; members: T[] }

/** Arrange ordered project nodes into top-level ungrouped rows and leader-anchored group trees. */
export function buildDirectoryNodeTree<T extends { id: string }>(
  orderedNodes: readonly T[],
  groups: readonly AgentGroup[],
): DirectoryNodeTreeEntry<T>[] {
  const byId = new Map(orderedNodes.map(node => [node.id, node]))
  const orderRank = new Map(orderedNodes.map((node, index) => [node.id, index]))
  const memberToGroup = new Map<string, AgentGroup>()
  const activeGroups: { group: AgentGroup; leader: T; members: T[] }[] = []

  for (const group of groups) {
    if (group.dissolved) continue
    const present = group.members
      .map(member => byId.get(member.node_id))
      .filter((node): node is T => node !== undefined)
    if (!present.length) continue
    const leader = present.find(node => node.id === group.leader_id) ?? present[0]!
    const members = present
      .filter(node => node.id !== leader.id)
      .sort((a, b) => (orderRank.get(a.id) ?? 0) - (orderRank.get(b.id) ?? 0))
    for (const node of present) memberToGroup.set(node.id, group)
    activeGroups.push({ group, leader, members })
  }

  const groupByLeaderId = new Map(activeGroups.map(item => [item.leader.id, item]))
  const entries: DirectoryNodeTreeEntry<T>[] = []
  for (const node of orderedNodes) {
    const grouped = groupByLeaderId.get(node.id)
    if (grouped) {
      entries.push({ kind: 'group', ...grouped })
      continue
    }
    if (memberToGroup.has(node.id)) continue
    entries.push({ kind: 'node', node })
  }
  return entries
}
