import type { Ref } from 'vue'
import type { BoardGridSettings } from './boardGrid'
import {
  computeNodeIdsInSelectionRect,
  selectionRectExceedsThreshold,
  selectionRectFromSession,
  type BoardSelectionSession,
} from './boardSelection'
import type { NodeCard } from './context'

export function useBoardMarqueeSelection(options: {
  cardWidth: number
  cardHeight: number
  selectedNodeId: Ref<string | null>
  selectedItemIds: Ref<string[]>
  selectionRect: Ref<{ x: number; y: number; width: number; height: number } | null>
  nodes: Ref<NodeCard[]>
  gridSettings: Ref<BoardGridSettings>
  startPan: (event: MouseEvent) => void
  getCanvasPoint: (event: PointerEvent | DragEvent) => { x: number; y: number }
  cancelBoardViewportScroll: () => void
  openGroupAt: (point: { x: number; y: number }) => void
  openEmptyBoardPanel: () => void
  selectNode: (id: string) => void
}) {
  const {
    cardWidth,
    cardHeight,
    selectedNodeId,
    selectedItemIds,
    selectionRect,
    nodes,
    gridSettings,
    startPan,
    getCanvasPoint,
    cancelBoardViewportScroll,
    openGroupAt,
    openEmptyBoardPanel,
    selectNode,
  } = options

  let selectionSession: BoardSelectionSession | null = null

  function onSelectionPointerMove(event: PointerEvent) {
    if (!selectionSession) return
    const { x, y } = getCanvasPoint(event)
    selectionSession.currentX = x
    selectionSession.currentY = y
    selectionRect.value = selectionRectFromSession(selectionSession)
  }

  function clearSelectionSession() {
    selectionSession = null
    selectionRect.value = null
    window.removeEventListener('pointermove', onSelectionPointerMove)
    window.removeEventListener('pointerup', onSelectionPointerUp)
    window.removeEventListener('blur', onSelectionPointerUp)
  }

  function onSelectionPointerUp(event?: Event) {
    const rect = selectionRect.value
    const session = selectionSession
    if (rect && session && selectionRectExceedsThreshold(rect)) {
      const selected = computeNodeIdsInSelectionRect({
        nodes: nodes.value,
        rect,
        cardWidth,
        cardHeight,
        grid: gridSettings.value,
      })
      const merged = new Set<string>(session.additive ? selectedItemIds.value : [])
      for (const id of selected) merged.add(id)
      selectedItemIds.value = Array.from(merged)
      if (selectedItemIds.value.length === 1) {
        const id = selectedItemIds.value[0]
        if (id && nodes.value.some((n) => n.id === id)) selectNode(id)
      }
    } else if (rect && event?.type === 'pointerup') {
      openGroupAt({ x: rect.x, y: rect.y })
    }
    clearSelectionSession()
  }

  function onBoardMouseDownCapture(event: MouseEvent) {
    if (event.button === 1) {
      startPan(event)
      return
    }
    if (event.button === 0) {
      cancelBoardViewportScroll()
      const target = event.target as HTMLElement | null
      const overItem = !!target?.closest(
        '.node-card, .node-side-editor, .node-output-routes-panel, .modal, .context-menu, .group-frame-label, .group-resize-handle',
      )
      if (!overItem) {
        if (!(event.ctrlKey || event.metaKey || event.shiftKey || event.altKey)) openEmptyBoardPanel()
        if (!event.ctrlKey) {
          selectedItemIds.value = []
          selectedNodeId.value = null
        }
        const pt = getCanvasPoint(event as unknown as PointerEvent)
        selectionSession = { startX: pt.x, startY: pt.y, currentX: pt.x, currentY: pt.y, additive: !!event.ctrlKey }
        selectionRect.value = selectionRectFromSession(selectionSession)
        window.addEventListener('pointermove', onSelectionPointerMove)
        window.addEventListener('pointerup', onSelectionPointerUp)
        window.addEventListener('blur', onSelectionPointerUp)
      }
    }
    if (event.button === 2) {
      const target = event.target as HTMLElement | null
      if (!target?.closest('.node-card, .node-side-editor, .node-output-routes-panel, .modal, .context-menu')) {
        event.preventDefault()
      }
    }
  }

  return {
    onBoardMouseDownCapture,
    clearSelectionSession,
  }
}
