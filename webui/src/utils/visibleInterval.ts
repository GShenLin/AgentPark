import { onBeforeUnmount, onMounted } from 'vue'

export interface VisibleIntervalHandle {
  start: () => void
  stop: () => void
}

/**
 * Creates a polling timer that pauses while `document.hidden` is true and runs
 * immediately on visibility return if at least `intervalMs` elapsed.
 */
export function createVisibleInterval(callback: () => void, intervalMs: number): VisibleIntervalHandle {
  let timer: ReturnType<typeof setInterval> | undefined
  let active = false
  let lastTickAt = 0

  function invoke() {
    lastTickAt = Date.now()
    callback()
  }

  function clearTimer() {
    if (timer !== undefined) {
      clearInterval(timer)
      timer = undefined
    }
  }

  function armTimer() {
    if (!active || timer !== undefined || document.hidden) return
    timer = setInterval(invoke, intervalMs)
  }

  function onVisibilityChange() {
    if (!active) return
    if (document.hidden) {
      clearTimer()
      return
    }
    if (Date.now() - lastTickAt >= intervalMs) invoke()
    armTimer()
  }

  function start() {
    if (active) return
    active = true
    lastTickAt = Date.now()
    document.addEventListener('visibilitychange', onVisibilityChange)
    armTimer()
  }

  function stop() {
    if (!active) return
    active = false
    document.removeEventListener('visibilitychange', onVisibilityChange)
    clearTimer()
  }

  return { start, stop }
}

export function useVisibleInterval(
  callback: () => void,
  intervalMs: number,
  options: { immediate?: boolean } = {},
): VisibleIntervalHandle {
  const handle = createVisibleInterval(callback, intervalMs)
  onMounted(() => {
    if (options.immediate) callback()
    handle.start()
  })
  onBeforeUnmount(() => {
    handle.stop()
  })
  return handle
}
