const pendingKey = 'agentpark.pending-phone-binding'
let bindingPort: MessagePort | undefined
const availability = new EventTarget()

export function installAndroidPhoneBinding() {
  if (!/\bAgentParkPhoneBinding\/1\b/.test(navigator.userAgent) || window !== window.top) return
  window.addEventListener('message', event => {
    if (!event.isTrusted || event.source !== null || event.data !== 'agentpark:phone-account-binding'
        || event.ports.length !== 1) return
    bindingPort?.close()
    bindingPort = event.ports[0]!
    bindingPort.start()
    availability.dispatchEvent(new Event('ready'))
  })
}

export function markPhoneLogin() {
  if (/\bAgentParkPhoneBinding\/1\b/.test(navigator.userAgent)) sessionStorage.setItem(pendingKey, '1')
}
export function phoneBindingPending() { return sessionStorage.getItem(pendingKey) === '1' }
export function completePhoneBinding() { sessionStorage.removeItem(pendingKey) }

export async function requestPhoneBindingCode(): Promise<string> {
  const signal = AbortSignal.timeout(35000)
  return new Promise((resolve, reject) => {
    const cleanup = new AbortController()
    signal.addEventListener('abort', () => {
      cleanup.abort()
      reject(new Error('手机节点未能及时响应。'))
    }, { signal: cleanup.signal })
    function request() {
      const port = bindingPort!
      port.addEventListener('message', event => {
        cleanup.abort()
        const value = event.data
        if (typeof value === 'string' && /^[A-Za-z0-9_-]{1,512}$/.test(value)) resolve(value)
        else reject(new Error(typeof value === 'string' && value.startsWith('error:')
          ? value.slice(6) : '手机节点返回的设备凭据无效。'))
      }, { signal: cleanup.signal, once: true })
      port.postMessage('bind')
    }
    if (bindingPort) request()
    else availability.addEventListener('ready', request, { signal: cleanup.signal, once: true })
  })
}
