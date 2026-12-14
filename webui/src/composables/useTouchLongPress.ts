import { getCurrentScope, onScopeDispose } from 'vue'

export interface TouchLongPressOptions<T> {
  delayMs?: number
  moveThresholdPx?: number
  onLongPress: (item: T, event: TouchEvent) => void
}

export function useTouchLongPress<T>(options: TouchLongPressOptions<T>) {
  const delayMs = options.delayMs ?? 480
  const moveThresholdPx = options.moveThresholdPx ?? 10
  let timer: ReturnType<typeof setTimeout> | null = null
  let startX = 0
  let startY = 0
  let suppressedUntil = 0

  function cancel() {
    if (timer !== null) {
      clearTimeout(timer)
      timer = null
    }
  }

  function onTouchStart(event: TouchEvent, item: T) {
    cancel()
    if (event.touches.length !== 1) return
    const touch = event.touches[0]
    if (!touch) return
    startX = touch.clientX
    startY = touch.clientY
    timer = setTimeout(() => {
      timer = null
      suppressedUntil = Date.now() + 700
      options.onLongPress(item, event)
    }, delayMs)
  }

  function onTouchMove(event: TouchEvent) {
    if (timer === null) return
    const touch = event.touches[0]
    if (!touch) {
      cancel()
      return
    }
    if (Math.hypot(touch.clientX - startX, touch.clientY - startY) > moveThresholdPx) {
      cancel()
    }
  }

  function onTouchEnd() {
    cancel()
  }

  function consumeSuppressedClick(): boolean {
    if (Date.now() <= suppressedUntil) {
      suppressedUntil = 0
      return true
    }
    return false
  }

  if (getCurrentScope()) onScopeDispose(cancel)

  return {
    onTouchStart,
    onTouchMove,
    onTouchEnd,
    onTouchCancel: cancel,
    consumeSuppressedClick,
    cancel,
  }
}
