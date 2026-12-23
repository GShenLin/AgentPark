import type { NodeSession } from '../nodeSessionsApi'

export type NodeSessionPartitions = {
  regular: NodeSession[]
  group: NodeSession[]
  archived: NodeSession[]
  groupProcessing: boolean
  groupUnreadCount: number
}

export function isGroupSession(session: NodeSession): boolean {
  return session.category === 'group'
}

export function partitionNodeSessions(sessions: readonly NodeSession[]): NodeSessionPartitions {
  const regular: NodeSession[] = []
  const group: NodeSession[] = []
  const archived: NodeSession[] = []
  let groupProcessing = false
  let groupUnreadCount = 0

  for (const item of sessions) {
    if (item.archived) {
      archived.push(item)
      continue
    }
    if (isGroupSession(item)) {
      group.push(item)
      if (item.processing) groupProcessing = true
      else if (item.unread_completion_id) groupUnreadCount += 1
      continue
    }
    regular.push(item)
  }

  return { regular, group, archived, groupProcessing, groupUnreadCount }
}

export function pickFallbackSession(sessions: readonly NodeSession[]): NodeSession | undefined {
  const { regular, group, archived } = partitionNodeSessions(sessions)
  return regular[0] ?? group[0] ?? archived[0]
}

export function pickInitialSession(sessions: readonly NodeSession[], lastId: string): NodeSession | undefined {
  if (lastId) {
    const remembered = sessions.find(item => item.id === lastId)
    if (remembered) return remembered
  }
  const { regular, group } = partitionNodeSessions(sessions)
  return regular[0] ?? group[0]
}

export function pickNextSessionAfterArchive(
  sessions: readonly NodeSession[],
  archivedIndex: number,
  archivedSession: NodeSession,
): NodeSession | undefined {
  const wasGroup = isGroupSession(archivedSession)
  const { regular, group } = partitionNodeSessions(sessions)
  const sameSection = wasGroup ? group : regular
  const otherSection = wasGroup ? regular : group
  return sessions.slice(archivedIndex + 1).find(row => !row.archived && isGroupSession(row) === wasGroup)
    ?? sameSection[sameSection.length - 1]
    ?? otherSection[0]
}
