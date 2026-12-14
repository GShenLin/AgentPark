import { type MessageEnvelope, type NodeInstanceConfig } from '../../api'
import { findAvailableGridGroup, occupiedGridCellKeys, type BoardGridSettings, type NodeGridPosition, type NodeGridUi } from './boardGrid'
import { messageToText } from './boardModel'
import type { NodeCard } from './context'

export function findDropTargetItemId(clientX: number, clientY: number, excludeIds: Set<string>) {
  const stack = typeof document.elementsFromPoint === 'function' ? document.elementsFromPoint(clientX, clientY) : []
  for (const el of stack) {
    const host = (el as HTMLElement | null)?.closest?.('[data-board-item-id]') as HTMLElement | null
    if (!host) continue
    const id = String(host.getAttribute('data-board-item-id') || '').trim()
    if (id && !excludeIds.has(id)) return id
  }
  return null
}

export function resolveLastItemPayload(
  itemId: string,
  nodes: NodeCard[],
  nodeConfigs: Record<string, NodeInstanceConfig>,
) {
  const cfg = (nodeConfigs as any)?.[itemId]
  const inflightText = messageToText((cfg as any)?.inflight?.payload as MessageEnvelope)
  if (inflightText) return inflightText
  const pendingList = Array.isArray((cfg as any)?.pending) ? ((cfg as any).pending as any[]) : []
  if (pendingList.length > 0) {
    const pendingText = messageToText(pendingList[pendingList.length - 1]?.payload as MessageEnvelope)
    if (pendingText) return pendingText
  }
  const node = nodes.find((n) => n.id === itemId)
  if (node?.last_message && String(node.last_message).trim()) return String(node.last_message)
  if (cfg?.last_message != null && String(cfg.last_message).trim()) return String(cfg.last_message)
  return null
}

export function restoreNodePreviewPositions(
  itemIds: string[],
  nodes: NodeCard[],
  dragBatchStart: Record<string, NodeGridPosition> | null,
) {
  for (const itemId of itemIds) {
    const startPos = dragBatchStart?.[itemId]
    const node = startPos ? nodes.find((n) => n.id === itemId) : null
    if (!node || !startPos) continue
    node.ui.grid_x = startPos.grid_x
    node.ui.grid_y = startPos.grid_y
  }
}

export function settleNodeGridPositions(itemIds: string[], nodes: NodeCard[], gridSettings: BoardGridSettings) {
  const desired = new Map<string, NodeGridUi>()
  for (const itemId of itemIds) {
    const node = nodes.find((item) => item.id === itemId)
    if (node) desired.set(itemId, { ...node.ui })
  }
  const settled = findAvailableGridGroup(desired, occupiedGridCellKeys(nodes, gridSettings, itemIds), gridSettings)
  for (const [itemId, ui] of settled) {
    const node = nodes.find((item) => item.id === itemId)
    if (node) node.ui = ui
  }
}
