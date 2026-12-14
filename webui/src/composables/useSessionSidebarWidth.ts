import { onBeforeUnmount, ref, type Ref } from 'vue'

export const SESSION_SIDEBAR_WIDTH_KEY = 'agentpark.sessionSidebarWidth'
export const SESSION_SIDEBAR_DEFAULT_WIDTH = 160
export const SESSION_SIDEBAR_MIN_WIDTH = 120
export const SESSION_SIDEBAR_MAX_WIDTH = 420

function clampWidth(width: number, maxWidth = SESSION_SIDEBAR_MAX_WIDTH): number {
  const safeMax = Math.max(SESSION_SIDEBAR_MIN_WIDTH, Math.min(SESSION_SIDEBAR_MAX_WIDTH, maxWidth))
  return Math.max(SESSION_SIDEBAR_MIN_WIDTH, Math.min(safeMax, Math.round(width)))
}

function readStoredWidth(): number | null {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return null
    const raw = window.localStorage.getItem(SESSION_SIDEBAR_WIDTH_KEY)
    if (raw === null || raw.trim() === '') return null
    const parsed = Number(raw)
    if (!Number.isFinite(parsed) || parsed <= 0) return null
    return clampWidth(parsed)
  } catch {
    return null
  }
}

function writeStoredWidth(width: number): void {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return
    window.localStorage.setItem(SESSION_SIDEBAR_WIDTH_KEY, String(width))
  } catch {
    // Storage is optional.
  }
}

// Shared reactive width preserves dragged size immediately when switching agents.
const sharedSidebarWidth = ref<number>(readStoredWidth() ?? SESSION_SIDEBAR_DEFAULT_WIDTH)

export function resetSharedSessionSidebarWidthForTests(): void {
  sharedSidebarWidth.value = readStoredWidth() ?? SESSION_SIDEBAR_DEFAULT_WIDTH
}

export function useSessionSidebarWidth(
  containerEl: Ref<HTMLElement | null>,
  sidebarEl: Ref<HTMLElement | null>,
) {
  const isResizing = ref(false)
  let dragSession: { clientX: number; width: number } | null = null

  function maxWidthLimit(): number {
    const containerWidth = containerEl.value?.clientWidth || 0
    if (containerWidth > 0) {
      return Math.max(
        SESSION_SIDEBAR_MIN_WIDTH,
        Math.min(SESSION_SIDEBAR_MAX_WIDTH, Math.floor(containerWidth * 0.5)),
      )
    }
    return SESSION_SIDEBAR_MAX_WIDTH
  }

  function applyWidth(nextWidth: number, { persist = false }: { persist?: boolean } = {}): void {
    const clamped = clampWidth(nextWidth, maxWidthLimit())
    sharedSidebarWidth.value = clamped
    if (persist) writeStoredWidth(clamped)
  }

  function syncFromStorage(): void {
    const stored = readStoredWidth()
    if (stored !== null) sharedSidebarWidth.value = clampWidth(stored, maxWidthLimit())
  }

  function onPointerMove(event: PointerEvent): void {
    if (!dragSession) return
    applyWidth(dragSession.width + (event.clientX - dragSession.clientX))
    event.preventDefault?.()
  }

  function stopResize(): void {
    if (!dragSession) return
    dragSession = null
    isResizing.value = false
    writeStoredWidth(sharedSidebarWidth.value)
    if (typeof window !== 'undefined' && typeof window.removeEventListener === 'function') {
      window.removeEventListener('pointermove', onPointerMove)
      window.removeEventListener('pointerup', stopResize)
      window.removeEventListener('pointercancel', stopResize)
      window.removeEventListener('blur', stopResize)
    }
    if (typeof document !== 'undefined' && document.body?.style) {
      document.body.style.cursor = ''
      document.body.style.userSelect = ''
    }
  }

  function startResize(event: PointerEvent): void {
    if (event.button !== 0) return
    event.preventDefault?.()
    event.stopPropagation?.()
    const measured = typeof sidebarEl.value?.getBoundingClientRect === 'function'
      ? sidebarEl.value.getBoundingClientRect().width
      : 0
    dragSession = {
      clientX: event.clientX,
      width: measured > 0 ? measured : sharedSidebarWidth.value,
    }
    isResizing.value = true
    if (typeof document !== 'undefined' && document.body?.style) {
      document.body.style.cursor = 'col-resize'
      document.body.style.userSelect = 'none'
    }
    if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
      window.addEventListener('pointermove', onPointerMove)
      window.addEventListener('pointerup', stopResize)
      window.addEventListener('pointercancel', stopResize)
      window.addEventListener('blur', stopResize)
    }
  }

  function resetWidth(): void {
    applyWidth(SESSION_SIDEBAR_DEFAULT_WIDTH, { persist: true })
  }

  function handleResizeKeydown(event: KeyboardEvent): void {
    const step = event.shiftKey ? 32 : 16
    if (event.key === 'ArrowRight') {
      event.preventDefault?.()
      applyWidth(sharedSidebarWidth.value + step, { persist: true })
    } else if (event.key === 'ArrowLeft') {
      event.preventDefault?.()
      applyWidth(sharedSidebarWidth.value - step, { persist: true })
    } else if (event.key === 'Home') {
      event.preventDefault?.()
      resetWidth()
    }
  }

  function onStorage(event: StorageEvent): void {
    if (event.key === SESSION_SIDEBAR_WIDTH_KEY) syncFromStorage()
  }

  syncFromStorage()
  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('storage', onStorage)
  }
  onBeforeUnmount(() => {
    stopResize()
    if (typeof window !== 'undefined' && typeof window.removeEventListener === 'function') {
      window.removeEventListener('storage', onStorage)
    }
  })

  return {
    sidebarWidth: sharedSidebarWidth,
    isResizing,
    startResize,
    resetWidth,
    handleResizeKeydown,
    syncFromStorage,
  }
}
