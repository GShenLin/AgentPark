import type { Ref } from 'vue'
import {
  cloneNodeInstance,
  getPasteAgentConfig,
  listAgentProfiles,
  type AgentProfile,
  type MessageEnvelope,
  type PasteAgentConfig,
} from '../../api'
import type { DroppedPathItem } from '../../composables/droppedPaths'
import {
  buildBoardPastePlan,
  makeBoardCopySnapshot,
  type BoardClipboardSnapshot,
  type BoardPastePlan,
} from './boardClipboard'
import { createBoardClipboardHandlers } from './boardClipboardHandlers'
import {
  boardPointToGridPosition,
  occupiedGridCellKeys,
  sanitizeNodeGridUi,
  type BoardGridSettings,
} from './boardGrid'
import { messageToText, normalizePasteAgentConfig, type BoardNodePlacement } from './boardModel'
import type { LinkItem, NodeCard } from './context'
import { buildPasteAgentMessage } from './pasteAgentClipboard'

export function useBoardClipboard(options: {
  currentGraphId: Ref<string | null>
  nodes: Ref<NodeCard[]>
  links: Ref<LinkItem[]>
  nodeNotes: Ref<Record<string, string>>
  gridSettings: Ref<BoardGridSettings>
  selectedItemIds: Ref<string[]>
  lastError: Ref<string | null>
  clipboardShortcuts?: boolean | (() => boolean)
  viewportPointAt: (clientX: number, clientY: number) => { x: number; y: number }
  makeUniqueId: (base: string, excludeId?: string) => string
  createNodeOnBoard: (
    typeId: string,
    nodeName: string,
    fields: Record<string, unknown> | undefined,
    placement: BoardNodePlacement,
    profile?: AgentProfile,
  ) => Promise<string | null>
  selectNode: (id: string) => void
  focusNodeInViewport: (nodeId: string) => Promise<boolean>
  sendNodeMessage: (nodeId: string, message: string | MessageEnvelope) => Promise<void>
  syncGraphSnapshot: () => void
  persistGraphConfig: (reason: string) => Promise<void>
  refreshNodeConfigsAndMemory: () => Promise<unknown>
}) {
  const {
    currentGraphId,
    nodes,
    links,
    nodeNotes,
    gridSettings,
    selectedItemIds,
    lastError,
    clipboardShortcuts,
    viewportPointAt,
    makeUniqueId,
    createNodeOnBoard,
    selectNode,
    focusNodeInViewport,
    sendNodeMessage,
    syncGraphSnapshot,
    persistGraphConfig,
    refreshNodeConfigsAndMemory,
  } = options

  let pasteCount = 0
  let pasteAgentConfigCache: PasteAgentConfig | null = null
  let lastBoardPointerClient: { x: number; y: number } | null = null

  function onBoardPointerMove(event: PointerEvent) {
    lastBoardPointerClient = { x: event.clientX, y: event.clientY }
  }

  function onBoardPointerLeave() {
    lastBoardPointerClient = null
  }

  function pasteAgentPlacement(): BoardNodePlacement {
    if (!lastBoardPointerClient) return { kind: 'selection-anchor' }
    return {
      kind: 'fixed',
      point: viewportPointAt(lastBoardPointerClient.x, lastBoardPointerClient.y),
    }
  }

  function buildPastePlanFromSnapshot(snapshot: BoardClipboardSnapshot, placement: BoardNodePlacement) {
    pasteCount += 1
    return buildBoardPastePlan({
      snapshot,
      offset: pasteCount,
      anchor: placement.kind === 'fixed' ? boardPointToGridPosition(placement.point, gridSettings.value) : undefined,
      occupied: occupiedGridCellKeys(nodes.value, gridSettings.value),
      grid: gridSettings.value,
      makeUniqueId,
      makeLinkId: () => `link-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
    })
  }

  async function clonePastePlanNodes(snapshot: BoardClipboardSnapshot, plan: BoardPastePlan, targetGraphId: string) {
    const sourceGraphId = String(snapshot.graphId || 'default').trim() || 'default'
    const targetNodesById = new Map(plan.nodes.map((node) => [node.id, node]))
    for (const sourceNode of snapshot.nodes) {
      const targetId = plan.idMap.get(sourceNode.id)
      const targetNode = targetId ? targetNodesById.get(targetId) : null
      if (!targetNode) throw new Error(`Missing pasted node for ${sourceNode.id}`)
      const cloned = await cloneNodeInstance(
        sourceNode.id,
        sourceGraphId,
        targetNode.id,
        targetNode.name,
        targetNode.ui,
        targetGraphId,
      )
      targetNode.ui = sanitizeNodeGridUi(cloned.ui)
    }
  }

  async function selectAndFocusPastedNodes(nodeIds: string[]) {
    const pastedNodeIds = nodeIds
      .map((id) => String(id || '').trim())
      .filter((id, index, values) => id && values.indexOf(id) === index && nodes.value.some((node) => node.id === id))
    if (!pastedNodeIds.length) return false
    selectedItemIds.value = pastedNodeIds
    if (pastedNodeIds.length === 1) selectNode(pastedNodeIds[0]!)
    return focusNodeInViewport(pastedNodeIds[0]!)
  }

  async function applyPastePlanToBoard(plan: BoardPastePlan, persistReason: string) {
    nodes.value.push(...plan.nodes)
    links.value.push(...plan.links)
    nodeNotes.value = { ...nodeNotes.value, ...plan.nodeNotes }
    syncGraphSnapshot()
    await selectAndFocusPastedNodes(plan.nodes.map((node) => node.id))
    await persistGraphConfig(persistReason)
    refreshNodeConfigsAndMemory().catch(() => null)
  }

  async function ensurePasteAgentConfigLoaded(forceReload = false) {
    if (!forceReload && pasteAgentConfigCache) return pasteAgentConfigCache
    try {
      const cfg = await getPasteAgentConfig()
      pasteAgentConfigCache = normalizePasteAgentConfig(cfg)
      return pasteAgentConfigCache
    } catch (error) {
      pasteAgentConfigCache = null
      throw new Error(error instanceof Error ? error.message : String(error || 'unknown error'))
    }
  }

  async function pasteClipboardContentAsAgent(
    rawText: string,
    images: DroppedPathItem[],
    placement: BoardNodePlacement,
  ) {
    const message = buildPasteAgentMessage(rawText, images)
    if (!messageToText(message).trim()) return false
    const pasteCfg = await ensurePasteAgentConfigLoaded(true)
    const profileId = String(pasteCfg.profile_id || '').trim()
    if (!profileId) {
      throw new Error('PasteAgent config profile_id is empty. Select a Profile in Settings → Default settings.')
    }
    const profile = (await listAgentProfiles()).find((item) => item.id === profileId)
    if (!profile) {
      throw new Error(`PasteAgent Profile "${profileId}" was not found. Select an existing Profile in Settings → Default settings.`)
    }
    const nodeName = String(profile.node_name || profile.name || profile.id).trim() || 'PasteAgent'
    const nodeId = await createNodeOnBoard(profile.node_type_id, nodeName, { ...(profile.fields || {}) }, placement, profile)
    if (!nodeId) return false
    await selectAndFocusPastedNodes([nodeId])
    await sendNodeMessage(nodeId, message)
    return true
  }

  const { onCopy: onWindowCopy, onPaste: onWindowPaste } = createBoardClipboardHandlers({
    active: () => typeof clipboardShortcuts === 'function' ? clipboardShortcuts() : clipboardShortcuts !== false,
    makeSnapshot: () => makeBoardCopySnapshot({
      graphId: currentGraphId.value || 'default',
      nodes: nodes.value,
      links: links.value,
      nodeNotes: nodeNotes.value,
      selectedItemIds: selectedItemIds.value,
    }),
    onCopied: () => { pasteCount = 0 },
    placement: pasteAgentPlacement,
    pasteSnapshot: async (snapshot, placement) => {
      const targetGraphId = currentGraphId.value || 'default'
      const plan = buildPastePlanFromSnapshot(snapshot, placement)
      await clonePastePlanNodes(snapshot, plan, targetGraphId)
      await applyPastePlanToBoard(plan, 'paste_snapshot')
    },
    pasteContent: pasteClipboardContentAsAgent,
    setError: error => { lastError.value = error },
  })

  return {
    onBoardPointerMove,
    onBoardPointerLeave,
    onWindowCopy,
    onWindowPaste,
  }
}
