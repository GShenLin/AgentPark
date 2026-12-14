import type { PointerDragDelta } from './pointerDrag'

export type EdgeResizeHandle = 'right' | 'left' | 'bottom' | 'bottom-right' | 'bottom-left'

export type EdgeResizeSession = {
  handle: EdgeResizeHandle
  startWidth: number
  startHeight: number
}

export function edgeResizeCursor(handle: EdgeResizeHandle) {
  if (handle === 'bottom') return 'ns-resize'
  if (handle === 'left' || handle === 'right') return 'ew-resize'
  if (handle === 'bottom-left') return 'nesw-resize'
  return 'nwse-resize'
}

export function edgeResizeSize(session: EdgeResizeSession, delta: PointerDragDelta) {
  let nextWidth = session.startWidth
  let nextHeight = session.startHeight

  if (session.handle === 'right' || session.handle === 'bottom-right') {
    nextWidth = session.startWidth + delta.dx
  } else if (session.handle === 'left' || session.handle === 'bottom-left') {
    nextWidth = session.startWidth - delta.dx
  }

  if (session.handle === 'bottom' || session.handle === 'bottom-right' || session.handle === 'bottom-left') {
    nextHeight = session.startHeight + delta.dy
  }

  return {
    width: Math.max(1, Math.round(nextWidth)),
    height: Math.max(1, Math.round(nextHeight)),
  }
}
