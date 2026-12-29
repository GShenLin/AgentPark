import { describe, expect, it, vi } from 'vitest'
import {
  bindNavigationHistoryShortcuts,
  resolveNavigationMouseButton,
  resolveNavigationShortcut,
  useNavigationHistory,
  type NavigationHistoryEntry,
} from '../src/composables/useNavigationHistory'

function entry(
  graphId: string | null,
  nodeId: string | null = null,
  sessionId: string | null = null,
  viewMode: NavigationHistoryEntry['viewMode'] = 'conversation',
): NavigationHistoryEntry {
  return { graphId, nodeId, sessionId, viewMode }
}

describe('useNavigationHistory', () => {
  it('deduplicates consecutive identical entries and steps back/forward', () => {
    const nav = useNavigationHistory()
    expect(nav.canGoBack.value).toBe(false)
    expect(nav.canGoForward.value).toBe(false)

    expect(nav.push(entry('g1', 'n1', 's1'))).toBe(true)
    expect(nav.push(entry('g1', 'n1', 's1'))).toBe(false)
    expect(nav.push(entry('g1', 'n2', 's2'))).toBe(true)
    expect(nav.push(entry('g2', 'n3', 's3'))).toBe(true)

    expect(nav.entries.value).toHaveLength(3)
    expect(nav.canGoBack.value).toBe(true)
    expect(nav.canGoForward.value).toBe(false)

    expect(nav.back()).toEqual(entry('g1', 'n2', 's2'))
    expect(nav.canGoBack.value).toBe(true)
    expect(nav.canGoForward.value).toBe(true)

    expect(nav.back()).toEqual(entry('g1', 'n1', 's1'))
    expect(nav.canGoBack.value).toBe(false)
    expect(nav.back()).toBeNull()

    expect(nav.forward()).toEqual(entry('g1', 'n2', 's2'))
    expect(nav.forward()).toEqual(entry('g2', 'n3', 's3'))
    expect(nav.canGoForward.value).toBe(false)
    expect(nav.forward()).toBeNull()
  })

  it('clears forward history when pushing a new destination after going back', () => {
    const nav = useNavigationHistory()
    nav.push(entry('g1', 'n1', 's1'))
    nav.push(entry('g1', 'n2', 's2'))
    nav.push(entry('g2', 'n3', 's3'))

    expect(nav.back()).toEqual(entry('g1', 'n2', 's2'))
    expect(nav.canGoForward.value).toBe(true)

    nav.push(entry('g3', 'n4', 's4'))
    expect(nav.canGoForward.value).toBe(false)
    expect(nav.entries.value).toEqual([
      entry('g1', 'n1', 's1'),
      entry('g1', 'n2', 's2'),
      entry('g3', 'n4', 's4'),
    ])
  })

  it('enforces maxEntries limit (default 100) by dropping oldest entries', () => {
    const nav = useNavigationHistory()
    for (let i = 0; i < 120; i += 1) {
      nav.push(entry('g1', `n${i}`, `s${i}`))
    }
    expect(nav.entries.value).toHaveLength(100)
    expect(nav.entries.value[0]).toEqual(entry('g1', 'n20', 's20'))
    expect(nav.current.value).toEqual(entry('g1', 'n119', 's119'))
  })

  it('ignores transient modal/picker pushes and suppresses pushes during runWithoutRecording', async () => {
    const nav = useNavigationHistory()
    nav.push(entry('g1', 'n1', 's1'))
    expect(nav.push(entry('g1', 'n2', 's2'), { transient: true })).toBe(false)
    await nav.runWithoutRecording(() => {
      expect(nav.push(entry('g2', 'n9', 's9'))).toBe(false)
    })
    expect(nav.entries.value).toEqual([entry('g1', 'n1', 's1')])
  })

  it('gracefully skips deleted nodes/sessions when stepping back/forward and prunes duplicates', () => {
    const nav = useNavigationHistory()
    nav.push(entry('g1', 'alive-1', 's1'))
    nav.push(entry('g1', 'deleted-node', 's2'))
    nav.push(entry('g1', 'alive-2', 's3'))
    nav.push(entry('g1', 'deleted-forward', 's4'))
    nav.push(entry('g1', 'alive-3', 's5'))

    const alive = new Set(['alive-1', 'alive-2', 'alive-3'])
    const exists = (item: NavigationHistoryEntry) => item.nodeId !== null && alive.has(item.nodeId)

    // Step back from alive-3 -> skips deleted-forward -> lands on alive-2
    expect(nav.back(exists)).toEqual(entry('g1', 'alive-2', 's3'))
    // Step back from alive-2 -> skips deleted-node -> lands on alive-1
    expect(nav.back(exists)).toEqual(entry('g1', 'alive-1', 's1'))
    expect(nav.back(exists)).toBeNull()
    // Step forward from alive-1 -> lands on alive-2 -> lands on alive-3
    expect(nav.forward(exists)).toEqual(entry('g1', 'alive-2', 's3'))
    expect(nav.forward(exists)).toEqual(entry('g1', 'alive-3', 's5'))
    expect(nav.forward(exists)).toBeNull()
  })

  it('prunes missing entries and collapses newly adjacent duplicates while preserving current pointer', () => {
    const nav = useNavigationHistory()
    nav.push(entry('g1', 'n1', 's1'))
    nav.push(entry('g1', 'removed', 's2'))
    nav.push(entry('g1', 'n1', 's1'))
    nav.push(entry('g1', 'n2', 's3'))

    const removed = nav.pruneMissing((item) => item.nodeId !== 'removed')
    expect(removed).toBe(2)
    expect(nav.entries.value).toEqual([
      entry('g1', 'n1', 's1'),
      entry('g1', 'n2', 's3'),
    ])
    expect(nav.current.value).toEqual(entry('g1', 'n2', 's3'))
  })
})

describe('navigation shortcuts and mouse buttons', () => {
  function keyEvent(overrides: Partial<KeyboardEvent> = {}) {
    return {
      key: 'ArrowLeft',
      altKey: true,
      shiftKey: false,
      ctrlKey: false,
      metaKey: false,
      defaultPrevented: false,
      repeat: false,
      isComposing: false,
      target: { tagName: 'DIV', isContentEditable: false } as unknown as EventTarget,
      ...overrides,
    }
  }

  it('recognizes Alt+ArrowLeft/Right and Alt+Shift+ArrowLeft/Right outside editable elements', () => {
    expect(resolveNavigationShortcut(keyEvent({ key: 'ArrowLeft', altKey: true, shiftKey: false }))).toBe('back')
    expect(resolveNavigationShortcut(keyEvent({ key: 'ArrowLeft', altKey: true, shiftKey: true }))).toBe('back')
    expect(resolveNavigationShortcut(keyEvent({ key: 'ArrowRight', altKey: true, shiftKey: false }))).toBe('forward')
    expect(resolveNavigationShortcut(keyEvent({ key: 'ArrowRight', altKey: true, shiftKey: true }))).toBe('forward')

    expect(resolveNavigationShortcut(keyEvent({ altKey: false }))).toBeNull()
    expect(resolveNavigationShortcut(keyEvent({ ctrlKey: true }))).toBeNull()
    expect(resolveNavigationShortcut(keyEvent({ target: { tagName: 'INPUT' } as unknown as EventTarget }))).toBeNull()
    expect(resolveNavigationShortcut(keyEvent({ target: { tagName: 'TEXTAREA' } as unknown as EventTarget }))).toBeNull()
    expect(resolveNavigationShortcut(keyEvent({
      target: { tagName: 'DIV', isContentEditable: true } as unknown as EventTarget,
    }))).toBeNull()
  })

  it('recognizes mouse buttons 3 and 4 and respects modal blocking when bound', () => {
    expect(resolveNavigationMouseButton({ button: 3, defaultPrevented: false })).toBe('back')
    expect(resolveNavigationMouseButton({ button: 4, defaultPrevented: false })).toBe('forward')
    expect(resolveNavigationMouseButton({ button: 0, defaultPrevented: false })).toBeNull()

    const listeners = new Map<string, (event: Event) => void>()
    const fakeWindow = {
      addEventListener: (type: string, fn: (event: Event) => void) => listeners.set(type, fn),
      removeEventListener: (type: string) => listeners.delete(type),
    } as unknown as Window

    const onBack = vi.fn()
    const onForward = vi.fn()
    let blocked = false
    const stop = bindNavigationHistoryShortcuts({ onBack, onForward, isBlocked: () => blocked }, fakeWindow)

    const preventDefault = vi.fn()
    listeners.get('keydown')?.({ ...keyEvent({ key: 'ArrowLeft' }), preventDefault } as unknown as Event)
    expect(onBack).toHaveBeenCalledTimes(1)
    expect(preventDefault).toHaveBeenCalledTimes(1)

    listeners.get('mouseup')?.({ button: 4, defaultPrevented: false, preventDefault } as unknown as Event)
    expect(onForward).toHaveBeenCalledTimes(1)

    blocked = true
    listeners.get('mouseup')?.({ button: 3, defaultPrevented: false, preventDefault } as unknown as Event)
    expect(onBack).toHaveBeenCalledTimes(1)

    stop()
    expect(listeners.size).toBe(0)
  })
})
