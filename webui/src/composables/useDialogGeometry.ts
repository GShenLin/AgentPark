import { onMounted, onScopeDispose, type Ref } from 'vue'
import '../styles/dialogGeometry.css'

type WindowControlsOverlay = { visible: boolean; getTitlebarAreaRect(): DOMRect }

export function useDialogGeometry(panel: Ref<HTMLElement | null>) {
  let session: AbortController | undefined
  const margin = 8
  const bounds = () => ({ width: document.documentElement.clientWidth, height: document.documentElement.clientHeight })
  const clamp = (value: number, min: number, max: number) => Math.min(Math.max(value, min), Math.max(min, max))

  function place(element: HTMLElement, x: number, y: number, width: number, height: number) {
    Object.assign(element.style, {
      inset: 'auto', margin: '0', transform: 'none', maxHeight: 'none', maxWidth: 'none',
      left: `${x}px`, top: `${y}px`, width: `${width}px`, height: `${height}px`,
    })
    element.dataset.dialogPositioned = 'true'
  }

  function onPointerDown(event: PointerEvent) {
    const element = panel.value
    const target = event.target
    if (!element || !(target instanceof Element) || event.button !== 0 || bounds().width <= 760) return
    const resize = !!target.closest('.dialog-resize-handle')
    const header = element.querySelector('header, [data-dialog-drag]')
    if (!resize && (!header?.contains(target) || target.closest('button, input, select, textarea, a, [contenteditable]'))) return

    event.preventDefault()
    const rect = element.getBoundingClientRect()
    session?.abort()
    const active = new window.AbortController()
    session = active
    const options = { signal: active.signal }
    const end = () => active.abort()
    window.addEventListener('pointermove', move => {
      if (move.pointerId !== event.pointerId) return
      const dx = move.clientX - event.clientX
      const dy = move.clientY - event.clientY
      const viewport = bounds()
      const overlay = (navigator as Navigator & { windowControlsOverlay?: WindowControlsOverlay }).windowControlsOverlay
      const topMargin = overlay?.visible ? overlay.getTitlebarAreaRect().bottom + 16 : margin
      const width = clamp(rect.width, 0, viewport.width - 2 * margin)
      const height = clamp(rect.height, 0, viewport.height - topMargin - margin)
      const left = clamp(rect.left, margin, viewport.width - width - margin)
      const top = clamp(rect.top, topMargin, viewport.height - height - margin)
      if (resize) {
        place(element, left, top,
          clamp(rect.width + dx, Math.min(340, width), viewport.width - left - margin),
          clamp(rect.height + dy, Math.min(240, height), viewport.height - top - margin))
      } else {
        place(element, clamp(rect.left + dx, margin, viewport.width - width - margin),
          clamp(rect.top + dy, topMargin, viewport.height - height - margin), width, height)
      }
    }, options)
    const finish = (stop: PointerEvent) => { if (stop.pointerId === event.pointerId) end() }
    window.addEventListener('pointerup', finish, options)
    window.addEventListener('pointercancel', finish, options)
    window.addEventListener('blur', end, options)
  }

  function resetPosition() {
    const element = panel.value
    if (!element?.dataset.dialogPositioned) return
    for (const key of ['inset', 'margin', 'transform', 'max-height', 'max-width', 'left', 'top', 'width', 'height']) {
      element.style.removeProperty(key)
    }
    delete element.dataset.dialogPositioned
  }
  onMounted(() => window.addEventListener('resize', resetPosition))
  onScopeDispose(() => { session?.abort(); if (typeof window !== 'undefined') window.removeEventListener('resize', resetPosition) })
  return { onPointerDown, resetPosition }
}
