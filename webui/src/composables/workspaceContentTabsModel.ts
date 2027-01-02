import type { FileReadContext } from '../api'
import type { NodeSession } from '../nodeSessionsApi'

export type WorkspaceSessionTab = {
  id: string
  kind: 'session'
  graphId: string
  nodeId: string
  nodeName: string
  nodeType?: string
  sessionId: string
  title: string
  archived: boolean
  processing: boolean
  unread: boolean
  pinned: boolean
  requestedReadCompletionId: string | null
}

export type WorkspaceAgentTab = {
  id: string
  kind: 'agent'
  graphId: string
  nodeId: string
  nodeName: string
  nodeType?: string
  title: string
  pinned: boolean
}

export type WorkspaceFileTab = {
  id: string
  kind: 'file'
  graphId: string | null
  path: string
  name: string
  title: string
  context: FileReadContext | null
  pinned: boolean
  dirty: boolean
}

export type WorkspaceContentTab = WorkspaceSessionTab | WorkspaceAgentTab | WorkspaceFileTab

export type OpenSessionTabInput = {
  graphId: string
  nodeId: string
  nodeName: string
  nodeType?: string
  session: NodeSession
  requestedReadCompletionId?: string | null
}

export type OpenAgentTabInput = {
  graphId: string
  nodeId: string
  nodeName: string
  nodeType?: string
}

export type OpenTabOptions = {
  pin?: boolean
  confirmReplace?: (tab: WorkspaceContentTab) => boolean
}

export type CloseTabOptions = {
  confirmClose?: (tab: WorkspaceContentTab) => boolean
}

export type ProjectTabBucket = {
  tabs: WorkspaceContentTab[]
  activeTabId: string
}

function normalizePathKey(path: string): string {
  const trimmed = String(path || '').trim().replace(/[\\/]+/g, '/')
  return /^[A-Za-z]:\//.test(trimmed) ? trimmed.toLowerCase() : trimmed
}

export function sessionTabId(graphId: string, nodeId: string, sessionId: string): string {
  return `session:${JSON.stringify([graphId, nodeId, sessionId])}`
}

export function agentTabId(graphId: string, nodeId: string): string {
  return `agent:${JSON.stringify([graphId, nodeId])}`
}

export function fileTabId(path: string): string {
  return `file:${normalizePathKey(path)}`
}

export function orderTabsPinnedFirst(tabs: WorkspaceContentTab[]): WorkspaceContentTab[] {
  const pinned: WorkspaceContentTab[] = []
  const unpinned: WorkspaceContentTab[] = []
  for (const tab of tabs) {
    if (tab.pinned) pinned.push(tab)
    else unpinned.push(tab)
  }
  return [...pinned, ...unpinned]
}

export function findReplaceablePreviewIndex(tabs: WorkspaceContentTab[], activeTabId: string): number {
  const activeIndex = tabs.findIndex(tab => tab.id === activeTabId && !tab.pinned)
  if (activeIndex >= 0) return activeIndex
  for (let index = tabs.length - 1; index >= 0; index -= 1) {
    if (!tabs[index]!.pinned) return index
  }
  return -1
}

export function syncBucketNodeSessions(
  bucket: ProjectTabBucket,
  nodeId: string,
  nodeName: string,
  sessions: readonly NodeSession[],
): ProjectTabBucket | null {
  if (!bucket.tabs.some(tab => tab.kind === 'session' && tab.nodeId === nodeId)) return null
  const byId = new Map(sessions.map(item => [item.id, item]))
  let changed = false
  const nextTabs: WorkspaceContentTab[] = []
  let removedActiveIndex = -1

  bucket.tabs.forEach(tab => {
    if (tab.kind !== 'session' || tab.nodeId !== nodeId) {
      nextTabs.push(tab)
      return
    }
    const row = byId.get(tab.sessionId)
    if (!row) {
      changed = true
      if (tab.id === bucket.activeTabId) removedActiveIndex = nextTabs.length
      return
    }
    const nextTitle = row.title || row.id
    const nextArchived = Boolean(row.archived)
    const nextProcessing = Boolean(row.processing)
    const nextUnread = Boolean(row.unread_completion_id)
    const nextNodeName = nodeName || tab.nodeName
    if (
      tab.title !== nextTitle
      || tab.nodeName !== nextNodeName
      || tab.archived !== nextArchived
      || tab.processing !== nextProcessing
      || tab.unread !== nextUnread
    ) {
      changed = true
      nextTabs.push({
        ...tab,
        nodeName: nextNodeName,
        title: nextTitle,
        archived: nextArchived,
        processing: nextProcessing,
        unread: nextUnread,
      })
    } else {
      nextTabs.push(tab)
    }
  })

  if (!changed) return null
  let nextActive = bucket.activeTabId
  if (removedActiveIndex >= 0) {
    const fallback = nextTabs[removedActiveIndex] ?? nextTabs[removedActiveIndex - 1]
    nextActive = fallback?.id ?? ''
  }
  return { tabs: nextTabs, activeTabId: nextActive }
}

export function syncBucketProjectNodes(
  bucket: ProjectTabBucket,
  nodes: readonly { id: string; name: string; typeId?: string }[],
): ProjectTabBucket | null {
  if (!bucket.tabs.length) return null
  const byId = new Map(nodes.map(node => [node.id, node]))
  let changed = false
  const nextTabs: WorkspaceContentTab[] = []
  let removedActiveIndex = -1

  bucket.tabs.forEach(tab => {
    if (tab.kind === 'file') {
      nextTabs.push(tab)
      return
    }
    const node = byId.get(tab.nodeId)
    if (!node) {
      changed = true
      if (tab.id === bucket.activeTabId) removedActiveIndex = nextTabs.length
      return
    }
    const nextNodeName = node.name || node.id
    if (tab.kind === 'agent' && (tab.nodeName !== nextNodeName || tab.title !== nextNodeName || tab.nodeType !== node.typeId)) {
      changed = true
      nextTabs.push({ ...tab, nodeName: nextNodeName, title: nextNodeName, nodeType: node.typeId })
    } else if (tab.kind === 'session' && (tab.nodeName !== nextNodeName || tab.nodeType !== node.typeId)) {
      changed = true
      nextTabs.push({ ...tab, nodeName: nextNodeName, nodeType: node.typeId })
    } else {
      nextTabs.push(tab)
    }
  })

  if (!changed) return null
  let nextActive = bucket.activeTabId
  if (removedActiveIndex >= 0) {
    const fallback = nextTabs[removedActiveIndex] ?? nextTabs[removedActiveIndex - 1]
    nextActive = fallback?.id ?? ''
  }
  return { tabs: nextTabs, activeTabId: nextActive }
}
