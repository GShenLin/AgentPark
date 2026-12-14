/** Keep cancellation active until the caller finishes consuming the response. */
export function combineAbortSignals(first: AbortSignal, second: AbortSignal) {
  const controller = new AbortController()
  const abortFirst = () => controller.abort(first.reason)
  const abortSecond = () => controller.abort(second.reason)

  if (first.aborted) abortFirst()
  else if (second.aborted) abortSecond()
  else {
    first.addEventListener('abort', abortFirst, { once: true })
    second.addEventListener('abort', abortSecond, { once: true })
  }

  return {
    signal: controller.signal,
    dispose() {
      first.removeEventListener('abort', abortFirst)
      second.removeEventListener('abort', abortSecond)
    },
  }
}
