/** Registration can run alongside ICE; binding RPC remains connection-owned. */
export async function prepareBoardWorker(signal?: AbortSignal, scope = '/'): Promise<void> {
  signal?.throwIfAborted()
  if (!navigator.serviceWorker) throw new Error('This browser does not support the cloud Board transport.')
  const worker = navigator.serviceWorker
  let timer: ReturnType<typeof setTimeout> | undefined
  let controllerChanged: (() => void) | undefined
  let abort: (() => void) | undefined
  try {
    const cancelled = new Promise<never>((_resolve, reject) => {
      timer = setTimeout(() => reject(new Error('页面请求通道准备超时，请重试。')), 15000)
      abort = () => reject(new DOMException('Board preparation cancelled.', 'AbortError'))
      signal?.addEventListener('abort', abort, { once: true })
    })
    await Promise.race([worker.register('/portal-sw.js', { scope }), cancelled])
    await Promise.race([worker.ready, cancelled])
    if (!worker.controller) {
      const controlled = new Promise<void>(resolve => {
        controllerChanged = () => { if (worker.controller) resolve() }
        worker.addEventListener('controllerchange', controllerChanged)
        controllerChanged() // Close the check/listener race.
      })
      await Promise.race([controlled, cancelled])
    }
  } finally {
    clearTimeout(timer)
    if (abort) signal?.removeEventListener('abort', abort)
    if (controllerChanged) worker.removeEventListener('controllerchange', controllerChanged)
  }
}
