import type { Ref } from 'vue'
import {
  updateNodeInstanceConfig,
  type MessageEnvelope,
  type NodeConfigChangeResponse,
  type NodeInstanceConfig,
} from '../../api'
import {
  clearPendingBoardPosition,
  didBoardItemsChangeGridPosition,
  rememberPendingBoardPositions,
  traceBoardDrag,
  type BoardPosition,
} from './boardDragState'
import {
  boardGridSettingsFromDefaults,
  normalizeBoardLayoutDefaults,
  sanitizeNodeGridUi,
  type BoardGridSettings,
  type BoardLayoutDefaults,
  type NodeGridPosition,
  type NodeGridUi,
} from './boardGrid'
import {
  findDropTargetItemId,
  resolveLastItemPayload,
  restoreNodePreviewPositions,
  settleNodeGridPositions,
} from './boardDragHelpers'
import { nodeCardStyle } from './boardLayout'
import { resolveNodeMoveIds } from './boardSelection'
import type { DragSession, NodeCard, SelectAndFocusNodeOptions } from './context'
import { createWindowPointerDrag, type PointerDragEnd } from './pointerDrag'
import { useBoardMarqueeSelection } from './useBoardMarqueeSelection'

export function useBoardSelectionAndDrag(options: {
  cardWidth: number
  cardHeight: number
  currentGraphId: Ref<string | null>
  selectedNodeId: Ref<string | null>
  selectedItemIds: Ref<string[]>
  selectionRect: Ref<{ x: number; y: number; width: number; height: number } | null>
  suppressClickUntil: Ref<number>
  lastError: Ref<string | null>
  nodes: Ref<NodeCard[]>
  nodeConfigs: Ref<Record<string, NodeInstanceConfig>>
  dragSession: Ref<DragSession>
  dragHoverTargetId: Ref<string | null>
  boardLayoutDefaults: Ref<BoardLayoutDefaults>
  gridSettings: Ref<BoardGridSettings>
  canvasScale: Ref<number>
  activeDragItemIds: Set<string>
  pendingUiPositions: Map<string, BoardPosition>
  nodeGraphDrag: Ref<any>
  nodeGraphDropTargetId: Ref<string>
  nodeGraphMoveRequest: Ref<any>
  nodeGraphMoveInProgress: Ref<boolean>
  startPan: (event: MouseEvent) => void
  getCanvasPoint: (event: PointerEvent | DragEvent) => { x: number; y: number }
  cancelBoardViewportScroll: () => void
  openGroupAt: (point: { x: number; y: number }) => void
  afterGroupNodeDrop: (itemIds: string[]) => Promise<void> | void
  syncGraphSnapshot: () => void
  persistGraphConfig: (reason: string) => Promise<void>
  detachLinks: (id: string) => void
  openEmptyBoardPanel: () => void
  selectNode: (id: string) => void
  selectAndFocusNode: (id: string, selection?: SelectAndFocusNodeOptions) => Promise<boolean>
  sendNodeMessage: (nodeId: string, message: string | MessageEnvelope) => Promise<void>
}) {
  const {
    cardWidth,
    cardHeight,
    currentGraphId,
    selectedNodeId,
    selectedItemIds,
    selectionRect,
    suppressClickUntil,
    lastError,
    nodes,
    nodeConfigs,
    dragSession,
    dragHoverTargetId,
    boardLayoutDefaults,
    gridSettings,
    canvasScale,
    activeDragItemIds,
    pendingUiPositions,
    nodeGraphDrag,
    nodeGraphDropTargetId,
    nodeGraphMoveRequest,
    nodeGraphMoveInProgress,
    startPan,
    getCanvasPoint,
    cancelBoardViewportScroll,
    openGroupAt,
    afterGroupNodeDrop,
    syncGraphSnapshot,
    persistGraphConfig,
    detachLinks,
    openEmptyBoardPanel,
    selectNode,
    selectAndFocusNode,
    sendNodeMessage,
  } = options

  let dragBatchStart: Record<string, NodeGridPosition> | null = null

  function getItemPosition(id: string) {
    const node = nodes.value.find((n) => n.id === id)
    return node?.ui ? { grid_x: node.ui.grid_x, grid_y: node.ui.grid_y } : null
  }

  function rememberPendingUiPositions(itemIds: Iterable<string>, reason: string) {
    rememberPendingBoardPositions({ itemIds, pending: pendingUiPositions, reason, getPosition: getItemPosition })
  }

  function clearPendingUiPosition(itemId: string, reason: string) {
    clearPendingBoardPosition({ itemId, pending: pendingUiPositions, reason })
  }

  function isNodeSelected(id: string) {
    return selectedItemIds.value.includes(id)
  }

  function isDragging(id: string) {
    return dragSession.value?.itemId === id
  }

  function itemStyle(id: string) {
    return nodeCardStyle({
      node: nodes.value.find((n) => n.id === id),
      dragging: isDragging(id),
      grid: gridSettings.value,
    })
  }

  function onItemClick(id: string, event: MouseEvent) {
    if (Date.now() < suppressClickUntil.value) return
    if (event.altKey) {
      detachLinks(id)
      return
    }
    if (event.ctrlKey) {
      const selected = new Set<string>(selectedItemIds.value)
      if (selected.has(id)) selected.delete(id)
      else selected.add(id)
      selectedItemIds.value = Array.from(selected)
      if (!selectedItemIds.value.length) selectedNodeId.value = null
      return
    }
    if (nodes.value.some((n) => n.id === id)) selectAndFocusNode(id).catch(() => null)
  }

  function applyBoardLayoutDefaults(value: unknown) {
    boardLayoutDefaults.value = normalizeBoardLayoutDefaults(value)
    gridSettings.value = boardGridSettingsFromDefaults(boardLayoutDefaults.value)
    syncGraphSnapshot()
    void persistGraphConfig('board_layout_defaults').catch((e: any) => {
      lastError.value = String(e?.message || e)
    })
  }

  async function persistDraggedItemPositions(itemIds?: Iterable<string>) {
    const graphId = currentGraphId.value || 'default'
    const include = itemIds ? new Set(itemIds) : null
    const tasks: Array<{ itemId: string; ui: NodeGridUi; request: Promise<NodeConfigChangeResponse> }> = []
    for (const node of nodes.value) {
      if (!node?.ui || (include && !include.has(node.id))) continue
      const ui = sanitizeNodeGridUi(node.ui)
      tasks.push({ itemId: node.id, ui, request: updateNodeInstanceConfig(node.id, { ui }, graphId) })
    }
    if (!tasks.length) return
    traceBoardDrag('persist_drag_start', { graphId, itemIds: tasks.map((task) => task.itemId) })
    const results = await Promise.allSettled(tasks.map((task) => task.request))
    const failures: string[] = []
    for (const [index, result] of results.entries()) {
      const task = tasks[index]
      if (!task) continue
      if (result.status === 'fulfilled') {
        const persistedUi = sanitizeNodeGridUi(result.value.after.ui)
        const node = nodes.value.find((item) => item.id === task.itemId)
        if (node) node.ui = persistedUi
        clearPendingUiPosition(task.itemId, 'persist_confirmed')
        traceBoardDrag('persist_drag_sent', { itemId: task.itemId, gridX: persistedUi.grid_x, gridY: persistedUi.grid_y })
        continue
      }
      clearPendingUiPosition(task.itemId, 'persist_failed')
      failures.push(`${task.itemId}: ${String(result.reason instanceof Error ? result.reason.message : result.reason)}`)
    }
    if (failures.length) throw new Error(`Failed to persist dragged item positions (${failures.join('; ')})`)
  }

  function moveDraggedNodes(event: PointerEvent, dx: number, dy: number, session: NonNullable<DragSession>) {
    if (!session.moved) {
      if (Math.hypot(dx, dy) <= 4) return
      session.moved = true
    }
    if (nodeGraphDrag.value?.nodeId === session.itemId) {
      nodeGraphDrag.value = { ...nodeGraphDrag.value, moved: true, clientX: event.clientX, clientY: event.clientY }
    }
    for (const itemId of session.movingIds) {
      const startPos = dragBatchStart?.[itemId]
      const node = startPos ? nodes.value.find((n) => n.id === itemId) : null
      if (!node || !startPos) continue
      node.ui.grid_x = Math.max(0, startPos.grid_x + Math.round(dx / gridSettings.value.cellWidth))
      node.ui.grid_y = Math.max(0, startPos.grid_y + Math.round(dy / gridSettings.value.cellHeight))
    }
    const payload = resolveLastItemPayload(session.itemId, nodes.value, nodeConfigs.value)
    dragHoverTargetId.value = !session.moved || !payload
      ? null
      : findDropTargetItemId(event.clientX, event.clientY, new Set(session.movingIds))
    event.preventDefault()
  }

  function finishNodeDrag(end: PointerDragEnd, session: NonNullable<DragSession>) {
    const movingIds = session.movingIds
    const targetId = findDropTargetItemId(end.clientX, end.clientY, new Set(movingIds))
    const payload = resolveLastItemPayload(session.itemId, nodes.value, nodeConfigs.value)
    const wasMoved = session.moved
    const releasedByPointer = end.pointerEvent?.type === 'pointerup'
    const graphMoveTargetId = String(nodeGraphDropTargetId.value || '').trim()
    const graphMoveDrag = nodeGraphDrag.value
    nodeGraphDrag.value = null
    nodeGraphDropTargetId.value = ''
    dragHoverTargetId.value = null
    activeDragItemIds.clear()
    if (!wasMoved) {
      if (releasedByPointer && session.focusOnClick && nodes.value.some((node) => node.id === session.itemId)) {
        suppressClickUntil.value = Date.now() + 250
        selectAndFocusNode(session.itemId).catch(() => null)
      }
      dragBatchStart = null
      traceBoardDrag('drag_end', { itemId: session.itemId, pointerId: session.pointerId, moved: false, targetId })
      return
    }
    suppressClickUntil.value = Date.now() + 250
    traceBoardDrag('drag_end', {
      itemId: session.itemId, pointerId: session.pointerId, moved: true, targetId, movingIds, sentByDrop: !!(targetId && payload),
    })
    if (
      releasedByPointer && graphMoveDrag?.moved && graphMoveDrag.nodeId === session.itemId &&
      graphMoveTargetId && graphMoveTargetId !== graphMoveDrag.sourceGraphId
    ) {
      restoreNodePreviewPositions(movingIds, nodes.value, dragBatchStart)
      syncGraphSnapshot()
      dragBatchStart = null
      nodeGraphMoveRequest.value = {
        sourceGraphId: graphMoveDrag.sourceGraphId, targetGraphId: graphMoveTargetId, nodeId: graphMoveDrag.nodeId, nonce: Date.now(),
      }
      if (end.pointerEvent?.cancelable) end.pointerEvent.preventDefault()
      return
    }
    if (targetId && payload) {
      restoreNodePreviewPositions(movingIds, nodes.value, dragBatchStart)
      syncGraphSnapshot()
      lastError.value = null
      if (releasedByPointer && nodes.value.some((n) => n.id === targetId)) selectNode(targetId)
      sendNodeMessage(targetId, payload).catch((e: any) => { lastError.value = String(e?.message || e) })
      dragBatchStart = null
      if (end.pointerEvent?.cancelable) end.pointerEvent.preventDefault()
      return
    }
    settleNodeGridPositions(movingIds, nodes.value, gridSettings.value)
    syncGraphSnapshot()
    const changedGridPosition = didBoardItemsChangeGridPosition({
      itemIds: movingIds, startPositions: dragBatchStart || {}, getPosition: getItemPosition,
    })
    if (releasedByPointer && !changedGridPosition && session.focusOnClick && nodes.value.some((node) => node.id === session.itemId)) {
      selectAndFocusNode(session.itemId).catch(() => null)
    }
    rememberPendingUiPositions(movingIds, 'end_drag')
    if (releasedByPointer && changedGridPosition) void afterGroupNodeDrop(movingIds)
    void persistDraggedItemPositions(movingIds).catch((e: any) => { lastError.value = String(e?.message || e) })
    void persistGraphConfig('end_drag')
    dragBatchStart = null
    if (end.pointerEvent?.cancelable) end.pointerEvent.preventDefault()
  }

  const nodeMoveDrag = createWindowPointerDrag<NonNullable<DragSession>>({
    session: dragSession,
    getPointerId: (session) => session.pointerId,
    getScale: () => canvasScale.value,
    cursor: 'move',
    onMove: (event, delta, session) => moveDraggedNodes(event, delta.dx, delta.dy, session),
    onEnd: (end, session) => finishNodeDrag(end, session),
  })

  function onItemPointerDown(id: string, event: PointerEvent) {
    if (event.button !== 0) return
    const target = event.target as HTMLElement | null
    if (target?.closest('button, input, textarea, select, a, .node-resize-handle')) return
    cancelBoardViewportScroll()
    dragHoverTargetId.value = null
    const movingIds = resolveNodeMoveIds(selectedItemIds.value, id)
    const focusOnClick = !(event.ctrlKey || event.metaKey || event.altKey)
    activeDragItemIds.clear()
    for (const itemId of movingIds) activeDragItemIds.add(itemId)
    dragBatchStart = {}
    for (const itemId of movingIds) {
      const pos = getItemPosition(itemId)
      if (pos) dragBatchStart[itemId] = { grid_x: pos.grid_x, grid_y: pos.grid_y }
    }
    const node = nodes.value.find((n) => n.id === id)
    if (!node) return
    nodeGraphDropTargetId.value = ''
    nodeGraphDrag.value = movingIds.length === 1 && !nodeGraphMoveInProgress.value
      ? { sourceGraphId: currentGraphId.value || 'default', nodeId: id, moved: false, clientX: event.clientX, clientY: event.clientY }
      : null
    nodeMoveDrag.start(
      { itemId: id, movingIds, pointerId: event.pointerId, moved: false, focusOnClick },
      event,
      { preventDefault: true, stopPropagation: true },
    )
    traceBoardDrag('drag_start', { itemId: id, pointerId: event.pointerId, selectedIds: movingIds, startX: node.ui.grid_x, startY: node.ui.grid_y })
  }

  async function resizeNodeCard(id: string, size: { width: number; height: number }, opts?: { persist?: boolean }) {
    const node = nodes.value.find((item) => item.id === id)
    if (!node) return
    const normalized = sanitizeNodeGridUi({ ...node.ui, width: size.width, height: size.height })
    node.ui.width = normalized.width
    node.ui.height = normalized.height
    syncGraphSnapshot()
    if (!opts?.persist) {
      activeDragItemIds.add(id)
      return
    }
    rememberPendingUiPositions([id], 'resize_node')
    activeDragItemIds.delete(id)
    try {
      await persistDraggedItemPositions([id])
      await persistGraphConfig('resize_node')
      clearPendingUiPosition(id, 'resize_node_saved')
    } catch (e: any) {
      clearPendingUiPosition(id, 'resize_node_failed')
      lastError.value = String(e?.message || e)
    }
  }

  const marquee = useBoardMarqueeSelection({
    cardWidth, cardHeight, selectedNodeId, selectedItemIds, selectionRect, nodes, gridSettings,
    startPan, getCanvasPoint, cancelBoardViewportScroll, openGroupAt, openEmptyBoardPanel, selectNode,
  })

  return {
    getItemPosition,
    rememberPendingUiPositions,
    clearPendingUiPosition,
    isNodeSelected,
    isDragging,
    itemStyle,
    onItemClick,
    onItemPointerDown,
    applyBoardLayoutDefaults,
    resizeNodeCard,
    onBoardMouseDownCapture: marquee.onBoardMouseDownCapture,
    reselectExistingItems: () => {
      const valid = new Set<string>(nodes.value.map((n) => n.id))
      selectedItemIds.value = selectedItemIds.value.filter((id) => valid.has(id))
    },
    stopNodeMoveDrag: () => nodeMoveDrag.stop(),
  }
}
