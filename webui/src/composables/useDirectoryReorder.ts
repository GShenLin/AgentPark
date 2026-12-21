import { onScopeDispose, type Ref } from 'vue'
import type { DirectorySide } from './useDirectoryArrangement'

const rowSelector = '[data-directory-sort-branch][data-directory-sort-key]'
const ungroupSelector = '[data-directory-ungroup-zone]'
type DropMode = DirectorySide | 'into' | 'ungroup'
type Destination = { element: HTMLElement; mode: DropMode }

export function useDirectoryReorder(nav: Ref<HTMLElement | null>, options: {
  enabled: () => boolean
  move: (
    branch: string,
    source: string,
    destination: string,
    side: DirectorySide,
    sourceParentGroupId: string | null,
    destinationParentGroupId: string | null,
  ) => void
  allowInto?: (branch: string, source: string, destination: string) => boolean
  dropInto?: (branch: string, source: string, destination: string) => void
  dropUngroup?: (branch: string, source: string, sourceParentGroupId: string | null) => void
  onDragState?: (state: { branch: string; key: string; parentGroupId: string | null } | null) => void
}) {
  let abort: AbortController | undefined
  let suppressClickUntil = 0

  function rowAt(target: EventTarget | null) {
    const row = target instanceof Element ? target.closest<HTMLElement>(rowSelector) : null
    return row && nav.value?.contains(row) ? row : null
  }

  function ungroupZoneAt(target: EventTarget | null) {
    const zone = target instanceof Element ? target.closest<HTMLElement>(ungroupSelector) : null
    return zone && nav.value?.contains(zone) ? zone : null
  }

  function onPointerDown(event: PointerEvent) {
    if (!event.isPrimary || event.button !== 0 || !options.enabled() || !(event.target instanceof Element)
      || event.target.closest('input, textarea, select, button:disabled, [data-directory-no-drag]')) return
    const source = rowAt(event.target)
    if (!source) return
    const branch = source.dataset.directorySortBranch!
    const key = source.dataset.directorySortKey!
    const sourceParentGroupId = source.dataset.directoryParentGroupId || null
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
      options.onDragState?.({ branch, key, parentGroupId: sourceParentGroupId })
      frame = requestAnimationFrame(autoScroll)
    }

    function markDestination() {
      const hit = document.elementFromPoint(x, y)
      const ungroupZone = options.dropUngroup ? ungroupZoneAt(hit) : null
      target?.element.removeAttribute('data-directory-drop')
      if (ungroupZone) {
        target = { element: ungroupZone, mode: 'ungroup' }
        target.element.dataset.directoryDrop = 'ungroup'
        return
      }
      const row = rowAt(hit)
      const next = row && row !== source && row.dataset.directorySortBranch === branch ? row : null
      if (!next) {
        target = null
        return
      }
      const rect = next.getBoundingClientRect()
      const destKey = next.dataset.directorySortKey!
      const destParentGroupId = next.dataset.directoryParentGroupId || null
      const canInto = Boolean(options.dropInto && options.allowInto?.(branch, key, destKey))
      let mode: DropMode
      if (destParentGroupId) {
        if (!canInto) {
          target = null
          return
        }
        mode = 'into'
      } else if (canInto && rect.height > 0) {
        const ratio = (y - rect.top) / rect.height
        mode = ratio < 0.25 ? 'before' : ratio > 0.75 ? 'after' : 'into'
      } else {
        mode = y >= rect.top + rect.height / 2 ? 'after' : 'before'
      }
      target = { element: next, mode }
      target.element.dataset.directoryDrop = target.mode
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
      if (active) options.onDragState?.(null)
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
          if (target && options.enabled()) {
            if (target.mode === 'ungroup') {
              options.dropUngroup?.(branch, key, sourceParentGroupId)
            } else if (target.mode === 'into') {
              options.dropInto?.(branch, key, target.element.dataset.directorySortKey!)
            } else {
              options.move(
                branch,
                key,
                target.element.dataset.directorySortKey!,
                target.mode,
                sourceParentGroupId,
                target.element.dataset.directoryParentGroupId || null,
              )
            }
          }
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
      options.onDragState?.(null)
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
    if (!row || !branch || row.dataset.directoryParentGroupId) return
    const siblings = Array.from(nav.value?.querySelectorAll<HTMLElement>(rowSelector) ?? [])
      .filter(item => item.dataset.directorySortBranch === branch && !item.dataset.directoryParentGroupId)
    const upward = event.key === 'ArrowUp'
    const target = siblings[siblings.indexOf(row) + (upward ? -1 : 1)]
    if (!target) return
    event.preventDefault()
    options.move(branch, row.dataset.directorySortKey!, target.dataset.directorySortKey!, upward ? 'before' : 'after', null, null)
  }

  onScopeDispose(() => abort?.abort())
  return { onPointerDown, onClickCapture, onKeyDown }
}
