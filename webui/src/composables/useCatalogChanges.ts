import { onScopeDispose } from 'vue'
import {
  createCatalogRevisionGuard,
  parseCatalogChangedEvent,
  type CatalogChangedEvent,
  type CatalogDomain,
} from '../eventStreamProtocol'
import { subscribeAppEvents } from './useAppEventStream'

export type CatalogChangeListener = (event: CatalogChangedEvent) => void

const globalRevisionGuard = createCatalogRevisionGuard()

export function subscribeCatalogChanges(
  domain: CatalogDomain | readonly CatalogDomain[],
  listener: CatalogChangeListener,
  options: { useGlobalRevisionGuard?: boolean } = {},
): () => void {
  const allowed = new Set<CatalogDomain>(Array.isArray(domain) ? domain : [domain])
  const guard = options.useGlobalRevisionGuard === false ? createCatalogRevisionGuard() : globalRevisionGuard

  return subscribeAppEvents((payload) => {
    const parsed = parseCatalogChangedEvent(payload)
    if (!parsed || !allowed.has(parsed.domain)) return
    if (!guard.accept(parsed)) return
    listener(parsed)
  })
}

export function useCatalogRefresh(
  domain: CatalogDomain,
  refresh: (event: CatalogChangedEvent) => Promise<void> | void,
  options: {
    matches?: (event: CatalogChangedEvent) => boolean
    onError?: (error: unknown) => void
  } = {},
): () => void {
  let inFlight = false
  let queuedEvent: CatalogChangedEvent | null = null
  let disposed = false
  const localGuard = createCatalogRevisionGuard()

  async function drain(initial: CatalogChangedEvent) {
    if (inFlight) {
      if (!queuedEvent || initial.revision >= queuedEvent.revision) {
        queuedEvent = initial
      }
      return
    }
    inFlight = true
    let next: CatalogChangedEvent | null = initial
    try {
      while (next && !disposed) {
        const current = next
        queuedEvent = null
        try {
          await refresh(current)
        } catch (error) {
          options.onError?.(error)
        }
        next = queuedEvent
      }
    } finally {
      inFlight = false
    }
  }

  const unsubscribe = subscribeAppEvents((payload) => {
    if (disposed) return
    const eventName = String(payload.event || '').trim().toLowerCase()
    if (eventName === 'stream_gap') {
      localGuard.reset()
      void drain({ domain, revision: 0, reason: String(payload.reason || 'stream_gap') })
      return
    }
    const parsed = parseCatalogChangedEvent(payload)
    if (!parsed || parsed.domain !== domain) return
    if (options.matches && !options.matches(parsed)) return
    if (!localGuard.accept(parsed)) return
    void drain(parsed)
  })

  const stop = () => {
    if (disposed) return
    disposed = true
    queuedEvent = null
    unsubscribe()
  }

  onScopeDispose(stop)
  return stop
}

export function resetGlobalCatalogRevisionGuard() {
  globalRevisionGuard.reset()
}
