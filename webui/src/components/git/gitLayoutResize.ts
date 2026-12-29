const SIDEBAR_WIDTH_KEY = 'agentpark:git-sidebar-width'
const COMMIT_FILES_HEIGHT_KEY = 'agentpark:git-commit-files-height'
const CHANGES_RATIO_KEY = 'agentpark:git-changes-ratio'

export const DEFAULT_SIDEBAR_WIDTH = 310
export const MIN_SIDEBAR_WIDTH = 220
export const MAX_SIDEBAR_WIDTH = 680

export const DEFAULT_COMMIT_FILES_HEIGHT = 104
export const MIN_COMMIT_FILES_HEIGHT = 44
export const MAX_COMMIT_FILES_HEIGHT = 480

export const DEFAULT_CHANGES_RATIO = 0.48
export const MIN_CHANGES_RATIO = 0.15
export const MAX_CHANGES_RATIO = 0.85

export function clampNumber(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value))
}

function readStoredNumber(key: string, fallback: number, min: number, max: number): number {
  if (typeof window === 'undefined') return fallback
  try {
    const parsed = Number(window.localStorage.getItem(key))
    if (Number.isFinite(parsed) && parsed >= min && parsed <= max) {
      return parsed
    }
  } catch {
    // Storage is optional.
  }
  return fallback
}

function writeStoredNumber(key: string, value: number) {
  if (typeof window === 'undefined') return
  try {
    window.localStorage.setItem(key, String(value))
  } catch {
    // Storage is optional.
  }
}

export function readGitSidebarWidth(): number {
  return Math.round(readStoredNumber(SIDEBAR_WIDTH_KEY, DEFAULT_SIDEBAR_WIDTH, MIN_SIDEBAR_WIDTH, MAX_SIDEBAR_WIDTH))
}

export function saveGitSidebarWidth(width: number) {
  writeStoredNumber(SIDEBAR_WIDTH_KEY, Math.round(clampNumber(width, MIN_SIDEBAR_WIDTH, MAX_SIDEBAR_WIDTH)))
}

export function readGitCommitFilesHeight(): number {
  return Math.round(
    readStoredNumber(
      COMMIT_FILES_HEIGHT_KEY,
      DEFAULT_COMMIT_FILES_HEIGHT,
      MIN_COMMIT_FILES_HEIGHT,
      MAX_COMMIT_FILES_HEIGHT,
    ),
  )
}

export function saveGitCommitFilesHeight(height: number) {
  writeStoredNumber(
    COMMIT_FILES_HEIGHT_KEY,
    Math.round(clampNumber(height, MIN_COMMIT_FILES_HEIGHT, MAX_COMMIT_FILES_HEIGHT)),
  )
}

export function readGitChangesRatio(): number {
  return readStoredNumber(CHANGES_RATIO_KEY, DEFAULT_CHANGES_RATIO, MIN_CHANGES_RATIO, MAX_CHANGES_RATIO)
}

export function saveGitChangesRatio(ratio: number) {
  const clamped = clampNumber(ratio, MIN_CHANGES_RATIO, MAX_CHANGES_RATIO)
  writeStoredNumber(CHANGES_RATIO_KEY, Number(clamped.toFixed(3)))
}

export function startPointerResize(options: {
  event: PointerEvent
  axis: 'x' | 'y'
  onMove: (delta: number) => void
  onEnd?: () => void
}): () => void {
  options.event.preventDefault()
  const startCoord = options.axis === 'x' ? options.event.clientX : options.event.clientY
  const prevCursor = document.body.style.cursor
  const prevUserSelect = document.body.style.userSelect
  document.body.style.cursor = options.axis === 'x' ? 'col-resize' : 'row-resize'
  document.body.style.userSelect = 'none'

  let active = true

  const handleMove = (moveEvent: PointerEvent) => {
    if (!active) return
    const current = options.axis === 'x' ? moveEvent.clientX : moveEvent.clientY
    options.onMove(current - startCoord)
  }

  const cleanup = () => {
    if (!active) return
    active = false
    window.removeEventListener('pointermove', handleMove)
    window.removeEventListener('pointerup', cleanup)
    window.removeEventListener('pointercancel', cleanup)
    document.body.style.cursor = prevCursor
    document.body.style.userSelect = prevUserSelect
    options.onEnd?.()
  }

  window.addEventListener('pointermove', handleMove)
  window.addEventListener('pointerup', cleanup)
  window.addEventListener('pointercancel', cleanup)
  return cleanup
}
