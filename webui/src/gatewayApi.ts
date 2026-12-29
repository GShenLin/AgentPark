import { getActiveApiBase, requestApiJson } from './api'

export type GatewayRequestProtocol = 'responses' | 'chat_completions' | 'messages' | 'images_generations' | 'images_edits'
export type GatewayProtocol = GatewayRequestProtocol | 'realtime_calls'

export type GatewayProvider = {
  id: string
  model: string
  protocol: 'responses' | 'openai_chat' | 'anthropic' | 'gemini' | 'images' | 'realtime_calls'
  protocols: GatewayRequestProtocol[]
  realtimeModel?: string
  authProvider: string
  kind: 'provider'
}

export type GatewaySourceError = {
  id: string
  error: string
}

export type GatewayModel = {
  id: string
  providerId: string
  protocols: GatewayProtocol[]
  enabled: boolean
}

export type GatewayKey = {
  id: string
  name: string
  prefix: string
  createdAt: number
  providerId: string | null
}

export type GatewaySettings = {
  enabled: boolean
  requireApiKey: boolean
  models: GatewayModel[]
  keys: GatewayKey[]
  providers: GatewayProvider[]
  sourceErrors: GatewaySourceError[]
}

export type GatewayCreateKeyResponse = {
  created: GatewayKey & { key: string }
  keys: GatewayKey[]
}

export type GatewayTestResponse = {
  ok: boolean
  status: number
  protocol: GatewayRequestProtocol
  model: string
  response: Record<string, unknown>
}

export type BillingCostCoverage = 'complete' | 'partial' | 'missing_rate' | 'missing_model'

export type BillingCostMetadata = {
  estimated_cost?: number | null
  estimatedCost?: number | null
  currency?: string | null
  coverage?: BillingCostCoverage | null
  missing_models?: string[] | null
  missingModels?: string[] | null
}

export type GatewayUsageTotals = BillingCostMetadata & {
  requestCount: number
  usageRequestCount: number
  missingUsageRequestCount: number
  inputTokens: number
  outputTokens: number
  totalTokens: number
  cachedInputTokens: number
  cacheWriteInputTokens: number
  reasoningOutputTokens: number
}

export type GatewayUsageBreakdown = 'device' | 'provider_account' | 'gateway_key' | 'account_device'

export type GatewayUsageIdentity = { id: string } & (
  | { kind: 'device'; keyName: null; deviceName: string; workspaceId?: string }
  | { kind: 'gateway_client'; keyName: null; deviceName: string; workspaceId: string; clientAddress: string }
  | { kind: 'unknown_client'; keyName: null; deviceName: string; workspaceId: string; clientAddress: null }
  | { kind: 'key'; keyName: string }
  | { kind: 'no_key' | 'legacy' | 'agent_node'; keyName: null }
  | { kind: 'unattributed'; keyName: null }
  | { kind: 'provider_account'; keyName: null; accountProvider: string; accountId: string; accountAlias?: string | null }
)

export type GatewayUsageAccount = GatewayUsageTotals & GatewayUsageIdentity

export type GatewayBillingRecord = GatewayUsageTotals & {
  date: string
  accountId: string
  providerAccountId?: string
  modelId: string
  taskId?: string
}

type GatewayBillingUnavailableDevice = { id: string; name: string; reason: 'offline' | 'permission_required' | 'unavailable' }

export type GatewayTaskBillingDay = {
  date: string
  records: (GatewayBillingRecord & { taskId: string })[]
  taskTitles: Partial<Record<string, string>>
  unavailableDevices: GatewayBillingUnavailableDevice[]
}

export type GatewayBillingCostBucket = {
  currency: string
  coverage: BillingCostCoverage
  estimated_cost: number | null
  missing_models: string[]
}

export type GatewayBillingCostSummary = GatewayBillingCostBucket & {
  by_model?: Record<string, GatewayBillingCostBucket>
  by_account?: Record<string, GatewayBillingCostBucket>
  by_date?: Record<string, GatewayBillingCostBucket>
}

type GatewayBillingMonthBase = {
  month: string
  today: string
  accounts: GatewayUsageIdentity[]
  days: { date: string }[]
  records: GatewayBillingRecord[]
  cost_summary?: GatewayBillingCostSummary
}

export type GatewayBillingMonth = GatewayBillingMonthBase & ({
  totals: GatewayUsageTotals
  accounts: GatewayUsageAccount[]
  days: { date: string; totals: GatewayUsageTotals; accounts: Partial<Record<string, GatewayUsageTotals>> }[]
  providerAccounts?: never
  unavailableDevices?: never
} | {
  providerAccounts: Extract<GatewayUsageIdentity, { kind: 'provider_account' | 'unattributed' }>[]
  unavailableDevices: GatewayBillingUnavailableDevice[]
  records: (GatewayBillingRecord & { providerAccountId: string })[]
})

function requestJson(path: string, init?: RequestInit) {
  return requestApiJson(getActiveApiBase(), path, init)
}

export async function getGatewaySettings(): Promise<GatewaySettings> {
  return requestJson('/api/gateway') as Promise<GatewaySettings>
}

export function getGatewayBilling(month: string, breakdown: GatewayUsageBreakdown, signal: AbortSignal): Promise<GatewayBillingMonth> {
  const query = new URLSearchParams({ breakdown })
  if (month) query.set('month', month)
  return requestJson(`/api/gateway/billing?${query}`, { signal }) as Promise<GatewayBillingMonth>
}

export function getGatewayTaskBilling(day: string, breakdown: GatewayUsageBreakdown, signal: AbortSignal): Promise<GatewayTaskBillingDay> {
  const query = new URLSearchParams({ day, breakdown })
  return requestJson(`/api/gateway/billing/tasks?${query}`, { signal }) as Promise<GatewayTaskBillingDay>
}

export type GatewayAccessRequest = {
  timestamp: string
  event: string
  requestId: string
  clientIp: string
  method: string
  path: string
  keyId: string | null
  keyName: string | null
  assignedProviderId: string | null
  providerId: string | null
  publicModel: string | null
  status: number | null
  reason: string | null
  errorType: string | null
  requestParameters: Record<string, number | boolean | { type: string; count?: number; valueOmitted?: boolean }> | null
  upstreamStreamError: {
    eventType: string
    code?: string
    errorType?: string
    parameter?: string
    incompleteReason?: string
    responseId?: string
    upstreamRequestId?: string
    sequenceNumber?: number
  } | null
  durationMs: number | null
}

export async function getGatewayAccess(): Promise<{ requests: GatewayAccessRequest[] }> {
  return requestJson('/api/gateway/access') as Promise<{ requests: GatewayAccessRequest[] }>
}

export type GatewayEgressStatus = {
  devices: {
    id: string
    name: string
    state: string
    local: boolean
    load_status: 'available' | 'disabled' | 'offline' | 'unavailable'
    routing: { priority: number; last_outcome: string | null; last_result_at: string | null; consecutive_failures: number } | null
    load: { inbound: number; outbound: number; capacity: number; model_in_flight: number; model_queued: number } | null
  }[]
  events: {
    id: string
    at: string
    host: string
    source: string
    trigger: string
    target_id: string | null
    target_name: string | null
    outcome: string
    finished_at: string | null
  }[]
}

export function getGatewayEgressStatus(signal: AbortSignal): Promise<GatewayEgressStatus> {
  return requestJson('/api/gateway/egress', { signal }) as Promise<GatewayEgressStatus>
}

export type GatewaySettingsDraft = Pick<GatewaySettings, 'enabled' | 'requireApiKey' | 'models'>

export async function updateGatewaySettings(payload: GatewaySettingsDraft): Promise<GatewaySettings> {
  return requestJson('/api/gateway', {
    method: 'PUT',
    body: JSON.stringify(payload),
  }) as Promise<GatewaySettings>
}

export async function createGatewayKey(payload: {
  name: string
  key?: string
}): Promise<GatewayCreateKeyResponse> {
  return requestJson('/api/gateway/keys', {
    method: 'POST',
    body: JSON.stringify(payload),
  }) as Promise<GatewayCreateKeyResponse>
}

export async function updateGatewayKey(keyId: string, providerId: string | null): Promise<{ keys: GatewayKey[] }> {
  return requestJson(`/api/gateway/keys/${encodeURIComponent(keyId)}`, {
    method: 'PATCH',
    body: JSON.stringify({ providerId }),
  }) as Promise<{ keys: GatewayKey[] }>
}

export async function deleteGatewayKey(keyId: string): Promise<{ deleted: boolean; keys: GatewayKey[] }> {
  return requestJson(`/api/gateway/keys/${encodeURIComponent(keyId)}`, {
    method: 'DELETE',
  }) as Promise<{ deleted: boolean; keys: GatewayKey[] }>
}

export async function testGateway(payload: {
  model: string
  providerId: string
  protocol: GatewayRequestProtocol
  prompt?: string
  images?: Array<{ image_url: string }>
}): Promise<GatewayTestResponse> {
  return requestJson('/api/gateway/test', {
    method: 'POST',
    body: JSON.stringify(payload),
  }) as Promise<GatewayTestResponse>
}
