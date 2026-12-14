import { canHandleWorkspaceClipboard } from '../../composables/workspaceClipboard'
import { uploadPastedImageFiles, type DroppedPathItem } from '../../composables/droppedPaths'
import { createBrowserUuid } from '../../utils/browserId'
import type { BoardClipboardSnapshot } from './boardClipboard'
import type { BoardNodePlacement } from './boardModel'
import {
  classifyBoardPaste,
  createBoardClipboardMarker,
  writeBoardClipboardMarker,
  type ActiveBoardClipboard,
} from './boardClipboardProtocol'

/** Board ownership is checked on every event, independently of listener order. */
export function createBoardClipboardHandlers(options: {
  active: () => boolean
  makeSnapshot: () => BoardClipboardSnapshot | null
  onCopied: () => void
  placement: () => BoardNodePlacement
  pasteSnapshot: (snapshot: BoardClipboardSnapshot, placement: BoardNodePlacement) => Promise<unknown>
  pasteContent: (text: string, images: DroppedPathItem[], placement: BoardNodePlacement) => Promise<unknown>
  setError: (error: string | null) => void
}) {
  let clipboard: ActiveBoardClipboard | null = null
  const reportError = (error: unknown) => options.setError(error instanceof Error ? error.message : String(error))

  function onCopy(event: ClipboardEvent) {
    if (!options.active() || !canHandleWorkspaceClipboard(event)) return
    const selection = window.getSelection()
    if (selection && !selection.isCollapsed && selection.toString().trim()) return
    const snapshot = options.makeSnapshot()
    if (!snapshot) return
    try {
      const marker = createBoardClipboardMarker(snapshot, createBrowserUuid())
      writeBoardClipboardMarker(event.clipboardData, marker)
      clipboard = { marker, snapshot }
      options.onCopied()
      options.setError(null)
      event.preventDefault()
    } catch (error) {
      reportError(error)
    }
  }

  function onPaste(event: ClipboardEvent) {
    if (!options.active() || !canHandleWorkspaceClipboard(event)) return
    try {
      const source = classifyBoardPaste(event.clipboardData, clipboard)
      if (source.kind === 'empty') return
      event.preventDefault()
      options.setError(null)
      const placement = options.placement()
      if (source.kind === 'board-nodes') {
        void options.pasteSnapshot(source.snapshot, placement).catch(reportError)
      } else if (source.kind === 'images') {
        void uploadPastedImageFiles(source.files, `paste-agent-${Date.now()}`)
          .then(images => options.pasteContent(source.text, images, placement))
          .catch(reportError)
      } else {
        void options.pasteContent(source.text, [], placement).catch(reportError)
      }
    } catch (error) {
      event.preventDefault()
      reportError(error)
    }
  }

  return { onCopy, onPaste }
}
