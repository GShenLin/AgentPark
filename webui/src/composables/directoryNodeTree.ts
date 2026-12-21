import type { AgentGroup } from '../groups/groupApi'

export type DirectoryNodeTreeEntry<T extends { id: string }> =
  | { kind: 'node'; node: T; parentGroup: AgentGroup | null }
  | {
    kind: 'group'
    group: AgentGroup
    leader: T
    parentGroup: AgentGroup | null
    members: DirectoryNodeTreeEntry<T>[]
  }

export interface DirectoryGroupIndex {
  ledGroupByNodeId: Map<string, AgentGroup>
  parentGroupByNodeId: Map<string, AgentGroup>
  isDescendant: (ancestorId: string, candidateId: string) => boolean
}

/** Index active board groups by leader role and subordinate (parent) role for tree queries. */
export function indexDirectoryGroups(groups: readonly AgentGroup[]): DirectoryGroupIndex {
  const ledGroupByNodeId = new Map<string, AgentGroup>()
  const parentGroupByNodeId = new Map<string, AgentGroup>()
  for (const group of groups) {
    if (group.dissolved || !group.members.length) continue
    const leaderId = group.leader_id && group.members.some(m => m.node_id === group.leader_id)
      ? group.leader_id
      : group.members[0]!.node_id
    ledGroupByNodeId.set(leaderId, group)
    for (const member of group.members) {
      if (member.node_id !== leaderId) {
        parentGroupByNodeId.set(member.node_id, group)
      }
    }
  }

  function isDescendant(ancestorId: string, candidateId: string): boolean {
    if (ancestorId === candidateId) return false
    const visited = new Set<string>()
    let current: string | null = candidateId
    while (current && !visited.has(current)) {
      visited.add(current)
      const parent = parentGroupByNodeId.get(current)
      if (!parent) return false
      const leaderId = parent.leader_id && parent.members.some(m => m.node_id === parent.leader_id)
        ? parent.leader_id
        : parent.members[0]?.node_id ?? null
      if (!leaderId) return false
      if (leaderId === ancestorId) return true
      current = leaderId
    }
    return false
  }

  return { ledGroupByNodeId, parentGroupByNodeId, isDescendant }
}

/** Arrange ordered project nodes into top-level rows and recursively nested leader-anchored group trees. */
export function buildDirectoryNodeTree<T extends { id: string }>(
  orderedNodes: readonly T[],
  groups: readonly AgentGroup[],
): DirectoryNodeTreeEntry<T>[] {
  const byId = new Map(orderedNodes.map(node => [node.id, node]))
  const orderRank = new Map(orderedNodes.map((node, index) => [node.id, index]))
  const ledGroupByNodeId = new Map<string, { group: AgentGroup; leader: T; directMembers: T[] }>()
  const parentGroupByNodeId = new Map<string, AgentGroup>()

  for (const group of groups) {
    if (group.dissolved) continue
    const present = group.members
      .map(member => byId.get(member.node_id))
      .filter((node): node is T => node !== undefined)
    if (!present.length) continue
    const leader = present.find(node => node.id === group.leader_id) ?? present[0]!
    const directMembers = present
      .filter(node => node.id !== leader.id)
      .sort((a, b) => (orderRank.get(a.id) ?? 0) - (orderRank.get(b.id) ?? 0))
    ledGroupByNodeId.set(leader.id, { group, leader, directMembers })
    for (const member of directMembers) {
      parentGroupByNodeId.set(member.id, group)
    }
  }

  const visited = new Set<string>()

  function buildEntry(node: T, parentGroup: AgentGroup | null): DirectoryNodeTreeEntry<T> {
    visited.add(node.id)
    const led = ledGroupByNodeId.get(node.id)
    if (!led) {
      return { kind: 'node', node, parentGroup }
    }
    const members: DirectoryNodeTreeEntry<T>[] = []
    for (const child of led.directMembers) {
      if (!visited.has(child.id)) {
        members.push(buildEntry(child, led.group))
      }
    }
    return {
      kind: 'group',
      group: led.group,
      leader: node,
      parentGroup,
      members,
    }
  }

  const entries: DirectoryNodeTreeEntry<T>[] = []
  for (const node of orderedNodes) {
    if (parentGroupByNodeId.has(node.id) || visited.has(node.id)) continue
    entries.push(buildEntry(node, null))
  }
  for (const node of orderedNodes) {
    if (!visited.has(node.id)) {
      entries.push(buildEntry(node, parentGroupByNodeId.get(node.id) ?? null))
    }
  }
  return entries
}
