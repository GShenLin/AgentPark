import { onScopeDispose, type Ref } from 'vue'
import type { DirectorySide } from './useDirectoryArrangement'

const rowSelector = '[data-directory-sort-branch][data-directory-sort-key]'
type Destination = { element: HTMLElement; side: DirectorySide }

export function useDirectoryReorder(nav: Ref<HTMLElement | null>, options: {
  enabled: () => boolean
  move: (branch: string, source: string, destination: string, side: DirectorySide) => void
}) {
  let abort: AbortController | undefined
  let suppressClickUntil = 0

  function rowAt(target: EventTarget | null) {
    const row = target instanceof Element ? target.closest<HTMLElement>(rowSelector) : null
    return row && nav.value?.contains(row) ? row : null
  }

  function onPointerDown(event: PointerEvent) {
    if (!event.isPrimary || event.button !== 0 || !options.enabled() || !(event.target instanceof Element)
      || event.target.closest('input, textarea, select, button:disabled')) return
    const source = rowAt(event.target)
    if (!source) return
    const branch = source.dataset.directorySortBranch!
    const key = source.dataset.directorySortKey!
    abort?.abort()
    const session = new AbortController()
    abort = session
    const listener = { signal: session.signal }
    let active = false
    let cancelled = false
    let target: Destination | null = null
    let frame = 0
    let hold: number | undefined
    let x = event.clientX
    let y = event.clientY

    function activate() {
      if (!source || active || !options.enabled() || !source.isConnected) return
      active = true
      source.dataset.directoryDragging = ''
      source.setPointerCapture(event.pointerId)
      frame = requestAnimationFrame(autoScroll)
    }

    function markDestination() {
      const row = rowAt(document.elementFromPoint(x, y))
      const next = row && row !== source && row.dataset.directorySortBranch === branch ? row : null
      const rect = next?.getBoundingClientRect()
      const side = rect && y >= rect.top + rect.height / 2 ? 'after' : 'before'
      target?.element.removeAttribute('data-directory-drop')
      target = next ? { element: next, side } : null
      if (target) target.element.dataset.directoryDrop = target.side
    }

    function autoScroll() {
      if (!nav.value || !active || cancelled) return
      const bounds = nav.value.getBoundingClientRect()
      const within = x >= bounds.left && x <= bounds.right && y >= bounds.top && y <= bounds.bottom
      const delta = !within ? 0 : y < bounds.top + 26 ? -5 : y > bounds.bottom - 26 ? 5 : 0
      if (delta) {
        nav.value.scrollTop += delta
        markDestination()
      }
      frame = requestAnimationFrame(autoScroll)
    }

    hold = window.setTimeout(activate, 260)

    session.signal.addEventListener('abort', () => {
      if (hold !== undefined) window.clearTimeout(hold)
      cancelAnimationFrame(frame)
      source.removeAttribute('data-directory-dragging')
      target?.element.removeAttribute('data-directory-drop')
      if (source.hasPointerCapture(event.pointerId)) source.releasePointerCapture(event.pointerId)
      if (abort === session) abort = undefined
    }, { once: true })

    window.addEventListener('pointermove', move => {
      if (move.pointerId !== event.pointerId) return
      x = move.clientX
      y = move.clientY
      if (active) {
        if (!cancelled) markDestination()
      } else if (Math.hypot(x - event.clientX, y - event.clientY) > 8) {
        if (move.pointerType === 'touch') session.abort()
        else {
          if (hold !== undefined) window.clearTimeout(hold)
          activate()
          markDestination()
        }
      }
    }, listener)

    window.addEventListener('pointerup', up => {
      if (up.pointerId !== event.pointerId) return
      if (active) {
        suppressClickUntil = performance.now() + 100
        if (!cancelled) {
          x = up.clientX
          y = up.clientY
          markDestination()
          if (target && options.enabled()) options.move(branch, key, target.element.dataset.directorySortKey!, target.side)
        }
      }
      session.abort()
    }, listener)
    window.addEventListener('pointercancel', cancel => { if (cancel.pointerId === event.pointerId) session.abort() }, listener)
    window.addEventListener('blur', () => session.abort(), listener)
    document.addEventListener('keydown', keydown => {
      if (keydown.key !== 'Escape') return
      keydown.preventDefault()
      if (!active) return session.abort()
      cancelled = true
      source.removeAttribute('data-directory-dragging')
      target?.element.removeAttribute('data-directory-drop')
    }, listener)
  }

  function onClickCapture(event: MouseEvent) {
    if (!event.detail || performance.now() >= suppressClickUntil) return
    suppressClickUntil = 0
    event.preventDefault()
    event.stopImmediatePropagation()
  }

  function onKeyDown(event: KeyboardEvent) {
    if (!event.altKey || !options.enabled() || (event.key !== 'ArrowUp' && event.key !== 'ArrowDown')) return
    const row = rowAt(event.target)
    const branch = row?.dataset.directorySortBranch
    if (!row || !branch) return
    const siblings = Array.from(nav.value?.querySelectorAll<HTMLElement>(rowSelector) ?? [])
      .filter(item => item.dataset.directorySortBranch === branch)
    const upward = event.key === 'ArrowUp'
    const target = siblings[siblings.indexOf(row) + (upward ? -1 : 1)]
    if (!target) return
    event.preventDefault()
    options.move(branch, row.dataset.directorySortKey!, target.dataset.directorySortKey!, upward ? 'before' : 'after')
  }

  onScopeDispose(() => abort?.abort())
  return { onPointerDown, onClickCapture, onKeyDown }
}
