import { accessRequestHeaders, syncCanonicalAccessUsername } from '../accessIdentity'
import type {
  AccessStatus,
  DesktopConversationLocation,
  FileItem,
  FileListResponse,
  ProviderInfo,
  RemoteWorker,
  RunInfo,
  WorkspaceBootstrap,
} from '../apiTypes'
import { setNodeOpenTraceTransport, traceNodeOpenRequest } from '../nodeOpenDiagnostics'
import { captureBoardRequest } from '../portal/boardRequests'
import { isRemoteBoard } from '../portal/environment'
import { createBrowserUuid } from '../utils/browserId'
import { waitForRestart } from '../utils/serverRestart'

const DEFAULT_API_BASE = isRemoteBoard() ? '' : (import.meta as any).env?.VITE_API_BASE || ''
const ACTIVE_REMOTE_KEY = 'agentpark.activeRemoteBaseUrl'

export function readActiveApiBase() {
  if (isRemoteBoard()) return ''
  try {
    return window.localStorage.getItem(ACTIVE_REMOTE_KEY) || DEFAULT_API_BASE
  } catch {
    return DEFAULT_API_BASE
  }
}

export function setActiveApiBase(baseUrl: string) {
  if (isRemoteBoard()) {
    if (baseUrl) throw new Error('Switch devices from the cloud device list.')
    return
  }
  try {
    window.localStorage.setItem(ACTIVE_REMOTE_KEY, String(baseUrl || '').replace(/\/$/, ''))
  } catch {
    // ignore local storage errors
  }
}

export function getActiveApiBase() {
  return readActiveApiBase()
}

export function apiEndpointLabel(baseUrl: string, path: string) {
  const safeBaseUrl = String(baseUrl || '').replace(/\/$/, '')
  if (safeBaseUrl) return `${safeBaseUrl}${path}`
  try {
    return `${window.location.origin}${path}`
  } catch {
    return `current origin${path}`
  }
}

function errorDetail(error: unknown) {
  return String((error as { message?: unknown })?.message || error || 'unknown error')
}

export class ApiHttpError extends Error {
  readonly status: number
  readonly detail: string

  constructor(status: number, detail = '') {
    const normalizedDetail = String(detail || '').trim()
    super(normalizedDetail ? `HTTP ${status}: ${normalizedDetail}` : `HTTP ${status}`)
    this.name = 'ApiHttpError'
    this.status = status
    this.detail = normalizedDetail
  }
}

export class ApiNetworkError extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'ApiNetworkError'
  }
}

function networkContext() {
  try {
    const connection = (navigator as Navigator & {
      connection?: {
        effectiveType?: unknown
        type?: unknown
        downlink?: unknown
        rtt?: unknown
      }
    }).connection
    const parts = [
      `time=${new Date().toISOString()}`,
      `page=${window.location.href}`,
      `online=${navigator.onLine}`,
      `visibility=${document.visibilityState}`,
    ]
    if (connection?.type) parts.push(`connection=${String(connection.type)}`)
    if (connection?.effectiveType) parts.push(`effectiveType=${String(connection.effectiveType)}`)
    if (connection?.downlink != null) parts.push(`downlink=${String(connection.downlink)}`)
    if (connection?.rtt != null) parts.push(`rtt=${String(connection.rtt)}`)
    return parts.join(', ')
  } catch {
    return 'browser network context unavailable'
  }
}

export function createApiNetworkError(baseUrl: string, path: string, init: RequestInit | undefined, error: unknown) {
  const method = String(init?.method || 'GET').toUpperCase()
  return new ApiNetworkError(
    `Network request failed for ${method} ${apiEndpointLabel(baseUrl, path)}: ${errorDetail(error)} (${networkContext()})`,
  )
}

export function createRequestTraceId() {
  return createBrowserUuid()
}

function waitForNetworkRetry(delayMs: number) {
  return new Promise<void>((resolve) => window.setTimeout(resolve, delayMs))
}

export async function retryApiNetworkRequest<T>(request: () => Promise<T>) {
  const retryDelaysMs = [400, 1_000]
  for (let attempt = 0; ; attempt += 1) {
    try {
      return await request()
    } catch (error) {
      const retryDelay = retryDelaysMs[attempt]
      if (!(error instanceof ApiNetworkError) || retryDelay == null) throw error
      await waitForNetworkRetry(retryDelay)
    }
  }
}

export async function requestApiJson(baseUrl: string, path: string, init?: RequestInit) {
  const boardRequest = isRemoteBoard() ? captureBoardRequest(init) : null
  try {
    if (boardRequest) init = { ...init, signal: boardRequest.signal }
    const diagnostic = traceNodeOpenRequest(path)
    const headers = new Headers(init?.headers)
    if (diagnostic) {
      headers.set('X-Node-Open-Trace', diagnostic.traceId)
      headers.set('X-Node-Open-Request', diagnostic.requestId)
    }
    for (const [name, value] of Object.entries(accessRequestHeaders())) {
      if (!headers.has(name)) headers.set(name, value)
    }
    if (init?.body != null && !headers.has('Content-Type')) {
      headers.set('Content-Type', 'application/json')
    }
    let res: Response
    try {
      res = await fetch(`${baseUrl}${path}`, {
        ...init,
        headers,
      })
    } catch (error) {
      boardRequest?.check()
      diagnostic?.mark('request_failed', { aborted: Number(!!init?.signal?.aborted) })
      if (init?.signal?.aborted) throw error
      throw createApiNetworkError(baseUrl, path, init, error)
    }
    boardRequest?.check()
    diagnostic?.mark('response_headers', {
      status: res.status,
      content_bytes: Number(res.headers.get('content-length') || 0),
    })
    if (!res.ok) {
      diagnostic?.mark('request_failed', { status: res.status })
      const text = await res.text().catch(() => '')
      boardRequest?.check()
      let detail = text.trim()
      if (detail) {
        try {
          const parsed = JSON.parse(detail)
          if (parsed && typeof parsed === 'object' && 'detail' in parsed) {
            detail = typeof parsed.detail === 'string' ? parsed.detail : JSON.stringify(parsed.detail)
          }
        } catch {
          // Keep the raw response body when it is not JSON.
        }
      }
      throw new ApiHttpError(res.status, detail)
    }
    const jsonStarted = performance.now()
    try {
      const payload = await res.json()
      boardRequest?.check()
      diagnostic?.mark('response_json', { body_and_json_ms: performance.now() - jsonStarted })
      return payload
    } catch (error) {
      boardRequest?.check()
      diagnostic?.mark('request_failed', {
        body_and_json_ms: performance.now() - jsonStarted,
        aborted: Number(!!init?.signal?.aborted),
      })
      throw error
    }
  } finally {
    boardRequest?.dispose()
  }
}

setNodeOpenTraceTransport(async (trace, attribution) => {
  const baseUrl = readActiveApiBase()
  const results = await Promise.allSettled([
    requestApiJson(
      baseUrl,
      `/api/nodes/instances/${encodeURIComponent(trace.node_id)}/open-diagnostics?graph_id=${encodeURIComponent(trace.graph_id)}`,
      { method: 'POST', body: JSON.stringify(trace) },
    ),
    requestApiJson(baseUrl, '/api/files/write', {
      method: 'POST',
      body: JSON.stringify({
        path: `logs/node-open-sources/${trace.trace_id}.json`,
        content: JSON.stringify(attribution, null, 2),
      }),
    }),
  ])
  const failures = results.filter((result): result is PromiseRejectedResult => result.status === 'rejected')
  if (failures.length) {
    throw new Error(
      `Failed to save node-open diagnostic evidence: ${failures.map(result => errorDetail(result.reason)).join(' | ')}`,
    )
  }
})

export async function apiFetch(path: string, init?: RequestInit) {
  return requestApiJson(readActiveApiBase(), path, init)
}

export async function localServerFetch(path: string, init?: RequestInit) {
  return requestApiJson(DEFAULT_API_BASE, path, init)
}

export async function getAccessStatus(): Promise<AccessStatus> {
  const status = await requestApiJson(readActiveApiBase(), '/api/access/status') as AccessStatus
  if (!isRemoteBoard() && !status.username_required && !status.is_local_client && !status.managed_account && !status.account_login_required) {
    syncCanonicalAccessUsername(status.username)
  }
  return status
}

export async function restartServer(): Promise<{ ok: boolean }> {
  const result = await localServerFetch('/api/system/restart', { method: 'POST' })
  if (!result.ok) throw new Error('The server did not accept the restart request.')
  await waitForRestart(result.instance_id, signal => localServerFetch('/api/system/status', {
    signal,
    cache: 'no-store',
  }))
  window.location.reload()
  return result
}

export async function exitServer(): Promise<{ ok: boolean }> {
  return localServerFetch('/api/system/exit', { method: 'POST' })
}

export async function waitForRemoteWorker(
  workerId: string,
  timeoutSeconds = 5,
): Promise<{ ok: boolean; worker: RemoteWorker }> {
  const id = String(workerId || '').trim()
  if (!id) throw new Error('remote worker_id is required')
  return apiFetch(`/api/remote-workers/${encodeURIComponent(id)}/wait-online`, {
    method: 'POST',
    body: JSON.stringify({ timeout_seconds: timeoutSeconds }),
  })
}

export async function listRemoteWorkerDirectories(
  workerId: string,
  path = '',
): Promise<FileListResponse & { parent_path: string | null; roots: FileItem[] }> {
  return apiFetch('/api/remote-workers/directories', {
    method: 'POST',
    body: JSON.stringify({ worker_id: workerId, path }),
  })
}

export async function listRuns(): Promise<RunInfo[]> {
  const data = await apiFetch('/api/runs')
  return (data?.runs || []) as RunInfo[]
}

export async function createRun(task: string): Promise<RunInfo> {
  const data = await apiFetch('/api/runs', { method: 'POST', body: JSON.stringify({ task }) })
  return data.run as RunInfo
}

export async function getRun(taskId: number): Promise<{ run: RunInfo }> {
  return apiFetch(`/api/runs/${taskId}`)
}

export async function getLeaderMemory(
  taskId: number,
  maxChars = 20000,
): Promise<{ memory_path: string | null; text: string }> {
  return apiFetch(`/api/runs/${taskId}/leader/memory?max_chars=${maxChars}`)
}

export async function sendLeaderMessage(taskId: number, message: string): Promise<void> {
  await apiFetch(`/api/runs/${taskId}/leader/messages`, {
    method: 'POST',
    body: JSON.stringify({ message }),
  })
}

export async function listProviders(): Promise<ProviderInfo[]> {
  const res = await apiFetch('/api/providers')
  return res.providers
}

export async function listTools(): Promise<string[]> {
  const res = await apiFetch('/api/tools')
  return res.tools
}

export async function loadWorkspaceBootstrap(): Promise<WorkspaceBootstrap> {
  return apiFetch('/api/workspace/bootstrap') as Promise<WorkspaceBootstrap>
}

export async function saveDesktopConversation(location: DesktopConversationLocation): Promise<void> {
  await apiFetch('/api/workspace/desktop-conversation', { method: 'PUT', body: JSON.stringify(location) })
}
