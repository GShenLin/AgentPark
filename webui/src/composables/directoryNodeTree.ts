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
  parentGroupsByNodeId: Map<string, AgentGroup[]>
  isMemberOfLeader: (memberId: string, leaderId: string) => boolean
}

/** Index active board groups by leader role and all subordinate memberships (many-to-many). */
export function indexDirectoryGroups(groups: readonly AgentGroup[]): DirectoryGroupIndex {
  const ledGroupByNodeId = new Map<string, AgentGroup>()
  const parentGroupsByNodeId = new Map<string, AgentGroup[]>()
  for (const group of groups) {
    if (group.dissolved || !group.members.length) continue
    const leaderId = group.leader_id && group.members.some(m => m.node_id === group.leader_id)
      ? group.leader_id
      : group.members[0]!.node_id
    ledGroupByNodeId.set(leaderId, group)
    for (const member of group.members) {
      if (member.node_id !== leaderId) {
        const list = parentGroupsByNodeId.get(member.node_id)
        if (list) list.push(group)
        else parentGroupsByNodeId.set(member.node_id, [group])
      }
    }
  }

  function isMemberOfLeader(memberId: string, leaderId: string): boolean {
    const ledGroup = ledGroupByNodeId.get(leaderId)
    if (!ledGroup) return false
    return ledGroup.members.some(member => member.node_id === memberId && member.node_id !== leaderId)
  }

  return { ledGroupByNodeId, parentGroupsByNodeId, isMemberOfLeader }
}

/**
 * Keep every node visible in the top-level directory list in user-arranged order.
 * Nodes that lead a group render as expandable leader entries listing their direct
 * member references underneath, allowing the same node to belong to multiple groups
 * (including mutual leader/member relationships) without hiding it from the main list.
 */
export function buildDirectoryNodeTree<T extends { id: string }>(
  orderedNodes: readonly T[],
  groups: readonly AgentGroup[],
): DirectoryNodeTreeEntry<T>[] {
  const byId = new Map(orderedNodes.map(node => [node.id, node]))
  const orderRank = new Map(orderedNodes.map((node, index) => [node.id, index]))
  const ledGroupByNodeId = new Map<string, { group: AgentGroup; leader: T; directMembers: T[] }>()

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
  }

  return orderedNodes.map(node => {
    const led = ledGroupByNodeId.get(node.id)
    if (!led) {
      return { kind: 'node', node, parentGroup: null }
    }
    return {
      kind: 'group',
      group: led.group,
      leader: node,
      parentGroup: null,
      members: led.directMembers.map(member => ({
        kind: 'node',
        node: member,
        parentGroup: led.group,
      })),
    }
  })
}
