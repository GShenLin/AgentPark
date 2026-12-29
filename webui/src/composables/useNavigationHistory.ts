import { computed, readonly, ref } from 'vue'
import type { DesktopWorkspacePanelId } from '../workspaceDirectoryFeatures'

export type NavigationViewMode = 'home' | 'board' | 'conversation' | DesktopWorkspacePanelId

export type NavigationHistoryEntry = {
  graphId: string | null
  nodeId: string | null
  sessionId: string | null
  viewMode: NavigationViewMode
}

export type NavigationHistoryPushOptions = {
  transient?: boolean
}

export type NavigationEntryExistsFn = (entry: NavigationHistoryEntry) => boolean

export type NavigationHistoryOptions = {
  maxEntries?: number
}

export type NavigationShortcutDirection = 'back' | 'forward' | null

const DEFAULT_MAX_ENTRIES = 100

function normalizeId(value: string | null | undefined): string | null {
  const trimmed = String(value ?? '').trim()
  return trimmed ? trimmed : null
}

export function normalizeNavigationEntry(entry: NavigationHistoryEntry): NavigationHistoryEntry {
  return {
    graphId: normalizeId(entry.graphId),
    nodeId: normalizeId(entry.nodeId),
    sessionId: normalizeId(entry.sessionId),
    viewMode: entry.viewMode,
  }
}

export function areNavigationEntriesEqual(
  left: NavigationHistoryEntry | null | undefined,
  right: NavigationHistoryEntry | null | undefined,
): boolean {
  if (!left || !right) return false
  return left.graphId === right.graphId
    && left.nodeId === right.nodeId
    && left.sessionId === right.sessionId
    && left.viewMode === right.viewMode
}

export function isEditableNavigationTarget(target: EventTarget | null): boolean {
  if (!target || typeof target !== 'object') return false
  const element = target as {
    isContentEditable?: boolean
    tagName?: string
    getAttribute?: (name: string) => string | null
    closest?: (selector: string) => unknown
  }
  if (element.isContentEditable) return true
  const tag = String(element.tagName || '').toUpperCase()
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true
  const contentEditable = element.getAttribute?.('contenteditable')
  if (contentEditable === '' || contentEditable === 'true') return true
  if (typeof element.closest === 'function') {
    return Boolean(element.closest('input, textarea, select, [contenteditable="true"], [contenteditable=""]'))
  }
  return false
}

export function resolveNavigationShortcut(
  event: Pick<KeyboardEvent, 'key' | 'altKey' | 'shiftKey' | 'ctrlKey' | 'metaKey' | 'defaultPrevented' | 'repeat' | 'isComposing' | 'target'>,
): NavigationShortcutDirection {
  if (event.defaultPrevented || event.repeat || event.isComposing) return null
  if (!event.altKey || event.ctrlKey || event.metaKey) return null
  if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return null
  if (isEditableNavigationTarget(event.target ?? null)) return null
  return event.key === 'ArrowLeft' ? 'back' : 'forward'
}

export function resolveNavigationMouseButton(
  event: Pick<MouseEvent, 'button' | 'defaultPrevented'>,
): NavigationShortcutDirection {
  if (event.defaultPrevented) return null
  if (event.button === 3) return 'back'
  if (event.button === 4) return 'forward'
  return null
}

export function bindNavigationHistoryShortcuts(
  handlers: {
    onBack: () => void
    onForward: () => void
    isBlocked?: () => boolean
  },
  target: Pick<Window, 'addEventListener' | 'removeEventListener'> = window,
): () => void {
  const onKeyDown = (event: Event) => {
    if (handlers.isBlocked?.()) return
    const direction = resolveNavigationShortcut(event as KeyboardEvent)
    if (!direction) return
    event.preventDefault()
    if (direction === 'back') handlers.onBack()
    else handlers.onForward()
  }

  const onMouseSuppress = (event: Event) => {
    if (handlers.isBlocked?.()) return
    const direction = resolveNavigationMouseButton(event as MouseEvent)
    if (direction) event.preventDefault()
  }

  const onMouseUp = (event: Event) => {
    if (handlers.isBlocked?.()) return
    const direction = resolveNavigationMouseButton(event as MouseEvent)
    if (!direction) return
    event.preventDefault()
    if (direction === 'back') handlers.onBack()
    else handlers.onForward()
  }

  target.addEventListener('keydown', onKeyDown)
  target.addEventListener('mousedown', onMouseSuppress)
  target.addEventListener('auxclick', onMouseSuppress)
  target.addEventListener('mouseup', onMouseUp)
  return () => {
    target.removeEventListener('keydown', onKeyDown)
    target.removeEventListener('mousedown', onMouseSuppress)
    target.removeEventListener('auxclick', onMouseSuppress)
    target.removeEventListener('mouseup', onMouseUp)
  }
}

export function useNavigationHistory(options: NavigationHistoryOptions = {}) {
  const maxEntries = Math.max(1, Math.floor(options.maxEntries ?? DEFAULT_MAX_ENTRIES))
  const entries = ref<NavigationHistoryEntry[]>([])
  const index = ref(-1)
  let suppressedDepth = 0

  const current = computed<NavigationHistoryEntry | null>(() => {
    return index.value >= 0 && index.value < entries.value.length ? entries.value[index.value]! : null
  })
  const canGoBack = computed(() => index.value > 0)
  const canGoForward = computed(() => index.value >= 0 && index.value < entries.value.length - 1)

  function push(rawEntry: NavigationHistoryEntry, pushOptions: NavigationHistoryPushOptions = {}): boolean {
    if (pushOptions.transient || suppressedDepth > 0) return false
    const entry = normalizeNavigationEntry(rawEntry)
    if (areNavigationEntriesEqual(current.value, entry)) return false

    const next = index.value >= 0 ? entries.value.slice(0, index.value + 1) : []
    next.push(entry)
    if (next.length > maxEntries) {
      next.splice(0, next.length - maxEntries)
    }
    entries.value = next
    index.value = next.length - 1
    return true
  }

  function replaceCurrent(rawEntry: NavigationHistoryEntry): boolean {
    if (suppressedDepth > 0 || index.value < 0 || index.value >= entries.value.length) return false
    const entry = normalizeNavigationEntry(rawEntry)
    if (areNavigationEntriesEqual(current.value, entry)) return false
    const next = [...entries.value]
    next[index.value] = entry
    entries.value = next
    return true
  }

  function pruneMissing(existsFn: NavigationEntryExistsFn): number {
    if (!entries.value.length) return 0
    const oldEntries = entries.value
    const oldIndex = index.value
    const next: NavigationHistoryEntry[] = []
    let nextIndex = -1
    let removed = 0

    for (let i = 0; i < oldEntries.length; i += 1) {
      const candidate = oldEntries[i]!
      if (!existsFn(candidate)) {
        removed += 1
        continue
      }
      if (next.length > 0 && areNavigationEntriesEqual(next[next.length - 1], candidate)) {
        removed += 1
        if (i <= oldIndex) nextIndex = next.length - 1
        continue
      }
      next.push(candidate)
      if (i <= oldIndex) nextIndex = next.length - 1
    }

    if (nextIndex < 0 && next.length > 0) nextIndex = 0
    entries.value = next
    index.value = nextIndex
    return removed
  }

  function back(existsFn?: NavigationEntryExistsFn): NavigationHistoryEntry | null {
    if (index.value <= 0) return null
    if (!existsFn) {
      index.value -= 1
      return entries.value[index.value] ?? null
    }

    const activeEntry = current.value
    const retainedPrefix: NavigationHistoryEntry[] = []
    let target: NavigationHistoryEntry | null = null
    let targetNewIndex = -1

    for (let i = index.value - 1; i >= 0; i -= 1) {
      const candidate = entries.value[i]!
      if (existsFn(candidate) && !areNavigationEntriesEqual(candidate, activeEntry)) {
        target = candidate
        for (let j = 0; j <= i; j += 1) {
          const item = entries.value[j]!
          if (j === i || existsFn(item)) {
            if (!retainedPrefix.length || !areNavigationEntriesEqual(retainedPrefix[retainedPrefix.length - 1], item)) {
              retainedPrefix.push(item)
            }
          }
        }
        targetNewIndex = retainedPrefix.length - 1
        break
      }
    }

    const tail = entries.value.slice(index.value)
    if (!target) {
      entries.value = tail
      index.value = tail.length ? 0 : -1
      return null
    }

    const combined = [...retainedPrefix]
    for (const item of tail) {
      if (!combined.length || !areNavigationEntriesEqual(combined[combined.length - 1], item)) {
        combined.push(item)
      }
    }
    entries.value = combined
    index.value = targetNewIndex
    return entries.value[index.value] ?? null
  }

  function forward(existsFn?: NavigationEntryExistsFn): NavigationHistoryEntry | null {
    if (index.value < 0 || index.value >= entries.value.length - 1) return null
    if (!existsFn) {
      index.value += 1
      return entries.value[index.value] ?? null
    }

    const activeEntry = current.value
    const prefix = entries.value.slice(0, index.value + 1)
    let foundAt = -1
    for (let i = index.value + 1; i < entries.value.length; i += 1) {
      const candidate = entries.value[i]!
      if (existsFn(candidate) && !areNavigationEntriesEqual(candidate, activeEntry)) {
        foundAt = i
        break
      }
    }

    if (foundAt < 0) {
      entries.value = prefix
      index.value = prefix.length - 1
      return null
    }

    const remaining = entries.value.slice(foundAt)
    const combined = [...prefix]
    let targetNewIndex = -1
    for (let i = 0; i < remaining.length; i += 1) {
      const item = remaining[i]!
      if (!combined.length || !areNavigationEntriesEqual(combined[combined.length - 1], item)) {
        combined.push(item)
      }
      if (i === 0) targetNewIndex = combined.length - 1
    }
    entries.value = combined
    index.value = targetNewIndex
    return entries.value[index.value] ?? null
  }

  async function runWithoutRecording<T>(fn: () => Promise<T> | T): Promise<T> {
    suppressedDepth += 1
    try {
      return await fn()
    } finally {
      suppressedDepth = Math.max(0, suppressedDepth - 1)
    }
  }

  function clear() {
    entries.value = []
    index.value = -1
  }

  return {
    entries: readonly(entries),
    index: readonly(index),
    current,
    canGoBack,
    canGoForward,
    push,
    replaceCurrent,
    back,
    forward,
    pruneMissing,
    runWithoutRecording,
    clear,
  }
}
