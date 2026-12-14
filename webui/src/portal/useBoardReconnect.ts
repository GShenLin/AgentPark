import { onMounted, onUnmounted, watch, type Ref } from 'vue'

export function useBoardReconnect(options: {
  ready: Ref<boolean>
  canReconnect: () => boolean
  reconnect: () => Promise<void>
  onError: (cause: unknown) => void
}) {
  let inFlight = false
  let disposed = false
  let failures = 0
  let timer: ReturnType<typeof setTimeout> | undefined
  const active = () => !disposed && !options.ready.value && options.canReconnect()
    && document.visibilityState === 'visible' && navigator.onLine !== false
  function cancelTimer() { clearTimeout(timer); timer = undefined }
  function schedule() {
    if (!active() || inFlight || timer) return
    timer = setTimeout(() => { timer = undefined; void resume() }, Math.min(1000 * 2 ** Math.min(failures, 4), 15000))
  }

  async function resume() {
    if (!active() || inFlight) return
    cancelTimer()
    inFlight = true
    try { await options.reconnect() }
    catch (cause) { if (!disposed) options.onError(cause) }
    finally {
      inFlight = false
      if (options.ready.value) failures = 0
      else { schedule(); failures += 1 }
    }
  }

  // Track eligibility too: a failed initial attempt or completed restart must
  // not strand the session merely because ready was already false.
  const stopWatching = watch(() => [options.ready.value, options.canReconnect()], () => {
    if (options.ready.value) { failures = 0; cancelTimer() }
    else if (active() && !timer) void resume()
    else if (!active()) cancelTimer()
  })
  const onResume = () => { cancelTimer(); if (active()) void resume() }
  onMounted(() => {
    document.addEventListener('visibilitychange', onResume)
    window.addEventListener('online', onResume)
    window.addEventListener('offline', onResume)
    window.addEventListener('pageshow', onResume)
  })
  onUnmounted(() => {
    disposed = true
    cancelTimer()
    stopWatching()
    document.removeEventListener('visibilitychange', onResume)
    window.removeEventListener('online', onResume)
    window.removeEventListener('offline', onResume)
    window.removeEventListener('pageshow', onResume)
  })
}
