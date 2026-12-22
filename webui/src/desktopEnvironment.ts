import { getActiveApiBase } from './api'
import { isPeerBoard } from './portal/environment'

export function isLocalDesktop() {
  if (typeof window === 'undefined' || typeof document === 'undefined'
    || typeof navigator === 'undefined' || !window.location) return false
  if (!navigator.platform.startsWith('Win') || isPeerBoard()) return false
  const page = new URL(window.location.href)
  const api = new URL(getActiveApiBase() || page.origin, page.origin)
  return page.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(page.hostname)
    && api.origin === page.origin && api.pathname === '/' && !api.search && !api.hash
}
