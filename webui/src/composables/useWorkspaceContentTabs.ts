import { computed, provide, ref, type ComputedRef, type Ref } from 'vue'
import type { NodeSession } from '../nodeSessionsApi'
import {
  fileTabDisplayName,
  sameWorkspaceFilePath,
  WorkspaceFileViewerActivePathKey,
  WorkspaceFileViewerOpenKey,
  type WorkspaceFileTab as FileViewerOpenInput,
} from '../components/workspaceFileViewer'
import {
  agentTabId,
  fileTabId,
  findReplaceablePreviewIndex,
  orderTabsPinnedFirst,
  sessionTabId,
  syncBucketNodeSessions,
  syncBucketProjectNodes,
  type CloseTabOptions,
  type OpenAgentTabInput,
  type OpenSessionTabInput,
  type OpenTabOptions,
  type ProjectTabBucket,
  type WorkspaceAgentTab,
  type WorkspaceContentTab,
  type WorkspaceFileTab,
  type WorkspaceSessionTab,
} from './workspaceContentTabsModel'

export {
  agentTabId,
  fileTabId,
  sessionTabId,
  type CloseTabOptions,
  type OpenAgentTabInput,
  type OpenSessionTabInput,
  type OpenTabOptions,
  type WorkspaceAgentTab,
  type WorkspaceContentTab,
  type WorkspaceFileTab,
  type WorkspaceSessionTab,
}

export function useWorkspaceContentTabs(options: {
  graphId: Ref<string | null> | ComputedRef<string | null>
  provideFileViewer?: boolean
  onFileOpened?: (file: FileViewerOpenInput) => void
}) {
  const buckets = ref<Record<string, ProjectTabBucket>>({})

  function resolveGraphKey(explicitGraphId?: string | null): string {
    return String(explicitGraphId || options.graphId.value || 'default').trim() || 'default'
  }

  function readBucket(graphKey: string): ProjectTabBucket {
    return buckets.value[graphKey] ?? { tabs: [], activeTabId: '' }
  }

  function writeBucket(graphKey: string, next: ProjectTabBucket) {
    buckets.value = {
      ...buckets.value,
      [graphKey]: {
        tabs: orderTabsPinnedFirst(next.tabs),
        activeTabId: next.activeTabId,
      },
    }
  }

  const currentGraphKey = computed(() => resolveGraphKey())
  const tabs = computed<WorkspaceContentTab[]>(() => readBucket(currentGraphKey.value).tabs)
  const activeTabId = computed<string>(() => readBucket(currentGraphKey.value).activeTabId)
  const activeTab = computed<WorkspaceContentTab | null>(() => {
    const bucket = readBucket(currentGraphKey.value)
    return bucket.tabs.find(tab => tab.id === bucket.activeTabId) ?? null
  })
  const activeFilePath = computed(() => activeTab.value?.kind === 'file' ? activeTab.value.path : '')

  function insertOrActivate(
    graphKey: string,
    nextTab: WorkspaceContentTab,
    openOptions: OpenTabOptions = {},
  ): WorkspaceContentTab | null {
    const bucket = readBucket(graphKey)
    const existingIndex = bucket.tabs.findIndex(item => item.id === nextTab.id)
    if (existingIndex >= 0) {
      const existing = bucket.tabs[existingIndex]!
      const merged: WorkspaceContentTab = {
        ...nextTab,
        pinned: existing.pinned || Boolean(openOptions.pin),
        ...(existing.kind === 'file' && nextTab.kind === 'file' ? { dirty: existing.dirty } : {}),
      } as WorkspaceContentTab
      const updated = bucket.tabs.map((item, idx) => idx === existingIndex ? merged : item)
      writeBucket(graphKey, { tabs: updated, activeTabId: merged.id })
      return merged
    }

    const previewIndex = openOptions.pin ? -1 : findReplaceablePreviewIndex(bucket.tabs, bucket.activeTabId)
    if (previewIndex >= 0) {
      const previewTab = bucket.tabs[previewIndex]!
      if (openOptions.confirmReplace && !openOptions.confirmReplace(previewTab)) {
        return null
      }
      const replaced = bucket.tabs.map((item, idx) => idx === previewIndex ? nextTab : item)
      writeBucket(graphKey, { tabs: replaced, activeTabId: nextTab.id })
      return nextTab
    }

    writeBucket(graphKey, {
      tabs: [...bucket.tabs, nextTab],
      activeTabId: nextTab.id,
    })
    return nextTab
  }

  function openSessionTab(input: OpenSessionTabInput, openOptions: OpenTabOptions = {}): WorkspaceSessionTab | null {
    const graphId = resolveGraphKey(input.graphId)
    const tab: WorkspaceSessionTab = {
      id: sessionTabId(graphId, input.nodeId, input.session.id),
      kind: 'session',
      graphId,
      nodeId: input.nodeId,
      nodeName: input.nodeName || input.nodeId,
      nodeType: input.nodeType,
      sessionId: input.session.id,
      title: input.session.title || input.session.id,
      archived: Boolean(input.session.archived),
      processing: Boolean(input.session.processing),
      unread: Boolean(input.session.unread_completion_id),
      pinned: Boolean(openOptions.pin),
      requestedReadCompletionId: input.requestedReadCompletionId ?? null,
    }
    return insertOrActivate(graphId, tab, openOptions) as WorkspaceSessionTab | null
  }

  function openAgentTab(input: OpenAgentTabInput, openOptions: OpenTabOptions = {}): WorkspaceAgentTab | null {
    const graphId = resolveGraphKey(input.graphId)
    const name = input.nodeName || input.nodeId
    const tab: WorkspaceAgentTab = {
      id: agentTabId(graphId, input.nodeId),
      kind: 'agent',
      graphId,
      nodeId: input.nodeId,
      nodeName: name,
      nodeType: input.nodeType,
      title: name,
      pinned: Boolean(openOptions.pin),
    }
    return insertOrActivate(graphId, tab, openOptions) as WorkspaceAgentTab | null
  }

  function openFileTab(input: FileViewerOpenInput, openOptions: OpenTabOptions = {}): WorkspaceFileTab | null {
    const path = String(input.path || '').trim()
    if (!path) return null
    const graphId = resolveGraphKey(input.context?.graphId)
    const bucket = readBucket(graphId)
    const existingByPath = bucket.tabs.find(
      item => item.kind === 'file' && sameWorkspaceFilePath(item.path, path),
    )
    const resolvedPath = existingByPath?.kind === 'file' ? existingByPath.path : path
    const name = fileTabDisplayName(resolvedPath, input.name)
    const tab: WorkspaceFileTab = {
      id: fileTabId(resolvedPath),
      kind: 'file',
      graphId,
      path: resolvedPath,
      name,
      title: name,
      context: input.context ?? (existingByPath?.kind === 'file' ? existingByPath.context : null),
      pinned: Boolean(openOptions.pin),
      dirty: existingByPath?.kind === 'file' ? existingByPath.dirty : false,
    }
    const opened = insertOrActivate(graphId, tab, openOptions) as WorkspaceFileTab | null
    if (opened) options.onFileOpened?.(input)
    return opened
  }

  function selectTab(tabId: string, explicitGraphId?: string | null) {
    const graphKey = resolveGraphKey(explicitGraphId)
    const bucket = readBucket(graphKey)
    if (!bucket.tabs.some(tab => tab.id === tabId)) return false
    if (bucket.activeTabId === tabId) return true
    writeBucket(graphKey, { tabs: bucket.tabs, activeTabId: tabId })
    return true
  }

  function setTabPinned(tabId: string, pinned: boolean, explicitGraphId?: string | null) {
    const graphKey = resolveGraphKey(explicitGraphId)
    const bucket = readBucket(graphKey)
    const index = bucket.tabs.findIndex(tab => tab.id === tabId)
    if (index < 0) return false
    const target = bucket.tabs[index]!
    if (target.pinned === pinned) return true
    const nextTabs = bucket.tabs.map((tab, idx) => idx === index ? { ...tab, pinned } : tab)
    writeBucket(graphKey, { tabs: nextTabs, activeTabId: bucket.activeTabId })
    return true
  }

  function togglePinTab(tabId: string, explicitGraphId?: string | null) {
    const graphKey = resolveGraphKey(explicitGraphId)
    const bucket = readBucket(graphKey)
    const target = bucket.tabs.find(tab => tab.id === tabId)
    if (!target) return false
    return setTabPinned(tabId, !target.pinned, graphKey)
  }

  function closeTab(tabId: string, closeOptions: CloseTabOptions = {}, explicitGraphId?: string | null) {
    const graphKey = resolveGraphKey(explicitGraphId)
    const bucket = readBucket(graphKey)
    const index = bucket.tabs.findIndex(tab => tab.id === tabId)
    if (index < 0) return false
    const target = bucket.tabs[index]!
    if (closeOptions.confirmClose && !closeOptions.confirmClose(target)) {
      return false
    }
    const nextTabs = bucket.tabs.filter((_, idx) => idx !== index)
    let nextActive = bucket.activeTabId
    if (bucket.activeTabId === tabId) {
      const fallback = nextTabs[index] ?? nextTabs[index - 1]
      nextActive = fallback?.id ?? ''
    }
    writeBucket(graphKey, { tabs: nextTabs, activeTabId: nextActive })
    return true
  }

  function setFileTabDirty(tabId: string, dirty: boolean, explicitGraphId?: string | null) {
    const graphKey = resolveGraphKey(explicitGraphId)
    const bucket = readBucket(graphKey)
    const index = bucket.tabs.findIndex(tab => tab.id === tabId && tab.kind === 'file')
    if (index < 0) return
    const target = bucket.tabs[index] as WorkspaceFileTab
    if (target.dirty === dirty) return
    const nextTabs = bucket.tabs.map((tab, idx) => idx === index ? { ...target, dirty } : tab)
    writeBucket(graphKey, { tabs: nextTabs, activeTabId: bucket.activeTabId })
  }

  function updateSessionTab(graphId: string, nodeId: string, session: NodeSession, nodeName?: string) {
    const graphKey = resolveGraphKey(graphId)
    const bucket = readBucket(graphKey)
    const id = sessionTabId(graphKey, nodeId, session.id)
    const index = bucket.tabs.findIndex(tab => tab.id === id && tab.kind === 'session')
    if (index < 0) return
    const target = bucket.tabs[index] as WorkspaceSessionTab
    const nextTitle = session.title || session.id
    const nextNodeName = nodeName || target.nodeName
    const nextArchived = Boolean(session.archived)
    const nextProcessing = Boolean(session.processing)
    const nextUnread = Boolean(session.unread_completion_id)
    if (
      target.title === nextTitle
      && target.nodeName === nextNodeName
      && target.archived === nextArchived
      && target.processing === nextProcessing
      && target.unread === nextUnread
    ) {
      return
    }
    const nextTabs = bucket.tabs.map((tab, idx) => idx === index
      ? {
          ...target,
          nodeName: nextNodeName,
          title: nextTitle,
          archived: nextArchived,
          processing: nextProcessing,
          unread: nextUnread,
        }
      : tab)
    writeBucket(graphKey, { tabs: nextTabs, activeTabId: bucket.activeTabId })
  }

  function syncNodeSessions(graphId: string, nodeId: string, nodeName: string, sessions: readonly NodeSession[]) {
    const graphKey = resolveGraphKey(graphId)
    const next = syncBucketNodeSessions(readBucket(graphKey), nodeId, nodeName, sessions)
    if (next) writeBucket(graphKey, next)
  }

  function syncProjectNodes(graphId: string, nodes: readonly { id: string; name: string; typeId?: string }[]) {
    const graphKey = resolveGraphKey(graphId)
    const next = syncBucketProjectNodes(readBucket(graphKey), nodes)
    if (next) writeBucket(graphKey, next)
  }

  function clearProjectTabs(graphId: string) {
    const graphKey = resolveGraphKey(graphId)
    if (!(graphKey in buckets.value)) return
    const next = { ...buckets.value }
    delete next[graphKey]
    buckets.value = next
  }

  if (options.provideFileViewer !== false) {
    provide(WorkspaceFileViewerOpenKey, file => {
      openFileTab(file)
    })
    provide(WorkspaceFileViewerActivePathKey, activeFilePath)
  }

  return {
    tabs,
    activeTabId,
    activeTab,
    activeFilePath,
    openSessionTab,
    openAgentTab,
    openFileTab,
    selectTab,
    setTabPinned,
    togglePinTab,
    closeTab,
    setFileTabDirty,
    updateSessionTab,
    syncNodeSessions,
    syncProjectNodes,
    clearProjectTabs,
  }
}

export type WorkspaceContentTabsController = ReturnType<typeof useWorkspaceContentTabs>
