import type { NodeCard } from './context'
import { nodeCardHeight, nodeCardWidth } from './boardModel'
import { gridPositionToBoardPoint, type BoardGridSettings } from './boardGrid'

type Point = { x: number; y: number }
export type BoardSize = { width: number; height: number }
export type BoardRect = Point & BoardSize

export const BOARD_CANVAS_PADDING_PX = 40

export function nodeCardBounds(node: NodeCard, grid: BoardGridSettings): BoardRect {
  return { ...gridPositionToBoardPoint(node.ui, grid), width: nodeCardWidth(node), height: nodeCardHeight(node) }
}

export function enclosingBoardRect(rects: readonly BoardRect[]): BoardRect | null {
  if (!rects.length) return null
  let { x, y, width, height } = rects[0]!
  let right = x + width
  let bottom = y + height
  for (const rect of rects.slice(1)) {
    x = Math.min(x, rect.x)
    y = Math.min(y, rect.y)
    right = Math.max(right, rect.x + rect.width)
    bottom = Math.max(bottom, rect.y + rect.height)
  }
  return { x, y, width: right - x, height: bottom - y }
}

function viewportPadding(viewport: BoardSize) {
  return { x: Math.min(BOARD_CANVAS_PADDING_PX, viewport.width / 4), y: Math.min(BOARD_CANVAS_PADDING_PX, viewport.height / 4) }
}

export function fitBoardScale(content: BoardSize, viewport: BoardSize) {
  const padding = viewportPadding(viewport)
  return Math.min(1, (viewport.width - 2 * padding.x) / content.width, (viewport.height - 2 * padding.y) / content.height)
}

export function getBoardSurface(bounds: BoardRect | null, viewport: BoardSize, scale: number, reference = bounds) {
  const frame = reference ?? { x: 0, y: 0, width: 0, height: 0 }
  const visible = bounds ?? frame
  const padding = viewportPadding(viewport)
  const x = Math.max(padding.x, (viewport.width - frame.width * scale) / 2) - frame.x * scale
  const y = Math.max(padding.y, (viewport.height - frame.height * scale) / 2) - frame.y * scale
  const origin = { x: Math.max(x, -visible.x * scale), y: Math.max(y, -visible.y * scale) }
  const width = Math.round(origin.x + (visible.x + visible.width) * scale + padding.x)
  const height = Math.round(origin.y + (visible.y + visible.height) * scale + padding.y)
  return {
    origin,
    // Let CSS fill the scrollport at its exact size. Writing the rounded client
    // dimension back at a fit can create overflow and toggle both scrollbars.
    overflowWidth: width > viewport.width ? width : null,
    overflowHeight: height > viewport.height ? height : null,
  }
}

export function nodeCardStyle(options: {
  node: NodeCard | undefined
  dragging: boolean
  grid: BoardGridSettings
}): Record<string, string | number> {
  const { node, grid } = options
  const bounds = node ? nodeCardBounds(node, grid) : { x: 0, y: 0, width: nodeCardWidth(undefined), height: nodeCardHeight(undefined) }
  return {
    left: `${bounds.x}px`,
    top: `${bounds.y}px`,
    width: `${bounds.width}px`,
    height: `${bounds.height}px`,
    zIndex: options.dragging ? 10 : 1,
  }
}
