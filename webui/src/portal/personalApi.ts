import { rememberOfflineHistoryAccess } from './offlineHistory'
import { markPhoneLogin } from '../mobile/androidPhoneBinding'
import { deviceDirectoryPath, isExplicitPhoneLogin, withPhoneLogin } from './portalLocation'

export type Authorization = { purpose: 'bind' | 'browser'; code: string }

export function accountAuthorization(value: string, origin: string): Authorization | undefined {
  let url: URL
  try { url = new URL(value) } catch { return }
  if (url.origin !== origin || url.username || url.password || url.pathname !== '/' || url.search) return
  const match = /^#(bind|browser)=([A-Za-z0-9_-]+)$/.exec(url.hash)
  if (!match?.[2] || match[2].length > 512 || (match[1] === 'browser' && match[2].length !== 43)) return
  return { purpose: match[1] as Authorization['purpose'], code: match[2] }
}

export class PersonalRequestError extends Error {
  readonly status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

export async function personalRequest(path: string, body?: Record<string, string>, method = 'POST', signal?: AbortSignal) {
  const response = await fetch('/portal/api/' + path, { method, cache: 'no-store', signal,
    headers: { 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined })
  if (!response.ok) {
    const data = await response.json().catch(() => null)
    throw new PersonalRequestError(response.status, typeof data?.detail === 'string' ? data.detail : 'HTTP ' + response.status)
  }
  return response
}

export function enterDirectory() {
  markPhoneLogin()
  rememberOfflineHistoryAccess(undefined)
  const url = new URL(location.href)
  const directory = withPhoneLogin(deviceDirectoryPath, isExplicitPhoneLogin(url.search))
  url.search = ''
  const next = accountAuthorization(url.href, location.origin)
  history.replaceState(history.state, '', directory + (next ? url.hash : ''))
  location.reload()
}
