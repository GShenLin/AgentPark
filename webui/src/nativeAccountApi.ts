import { getActiveApiBase, requestApiJson } from './api'
import type { CodexAuthStatus } from './settingsApi'

export type NativeAccountDirectoryItem = {
  id: string
  label: string
  summary: string
  harnesses: readonly { id: string; titleKey?: string }[]
  storeProviderId?: string
  oauthProviderId?: string
  cliLoginSupported?: boolean
  localCliSyncSupported?: boolean
}

export type AntigravityQuotaItem = {
  label: string
  remainingPercent: number | null
  usedPercent: number | null
  resetAt: string | null
  detail: string | null
}

export type AntigravityUsageResult = {
  checkedAt: number
  tier: string | null
  email: string | null
  items: AntigravityQuotaItem[]
  raw: Record<string, unknown> | unknown[]
}

export type LocalCliAccountDetail = {
  label: string
  value: string
}

export type LocalCliAccountStatus = {
  id: string
  label: string
  cliInstalled: boolean | null
  loggedIn: boolean | null
  account: string | null
  plan: string | null
  authMode: string | null
  expiresAt: string | null
  expired: boolean
  sourcePath: string | null
  details: LocalCliAccountDetail[]
  error: string | null
  supportsUsage: boolean
  supportsCodexSync: boolean
  checkedAt: number
}

export type LocalCodexQuotaWindow = {
  id: string
  remainingPercent: number
  windowSeconds: number | null
  resetsAt: number | null
}

export type LocalCodexQuotaResult = {
  windows: LocalCodexQuotaWindow[]
  checkedAt: number
}

export type LocalCliSyncResult = {
  accountId: string
  sourcePath?: string
  targetPath?: string
  status: CodexAuthStatus
  localAccount: LocalCliAccountStatus
}

export type LocalCliLoginResult = {
  started: boolean
  running?: boolean
  message?: string
  status: CodexAuthStatus
  localAccount: LocalCliAccountStatus
} | { kind: 'terminal' } | { kind: 'manual'; command: string }

export const BUILTIN_NATIVE_ACCOUNTS: readonly NativeAccountDirectoryItem[] = [
  { id: 'antigravity', label: 'GoogleAntigravity', summary: 'Antigravity CLI', harnesses: [{ id: 'antigravity' }], storeProviderId: 'antigravity' },
  {
    id: 'codex', label: 'OpenAI Codex', summary: 'Codex CLI / Codex ACP adapter',
    harnesses: [
      { id: 'codex', titleKey: 'settingsDetail.codexNativeCli' },
      { id: 'codex_acp', titleKey: 'settingsDetail.codexAcpAdapter' },
    ],
    storeProviderId: 'openai', oauthProviderId: 'openai', localCliSyncSupported: true,
  },
  { id: 'claude', label: 'Claude Code', summary: 'Claude CLI', harnesses: [{ id: 'claude' }], storeProviderId: 'anthropic', oauthProviderId: 'anthropic', localCliSyncSupported: true },
  { id: 'gemini_cli', label: 'Gemini CLI', summary: 'Gemini CLI', harnesses: [{ id: 'gemini_cli' }], storeProviderId: 'gemini-cli', localCliSyncSupported: true },
  { id: 'qwen_code', label: 'Qwen Code', summary: 'Qwen CLI', harnesses: [{ id: 'qwen_code' }], storeProviderId: 'qwen-code', localCliSyncSupported: true },
  { id: 'kimi_cli', label: 'Kimi Code CLI', summary: 'Kimi CLI', harnesses: [{ id: 'kimi_cli' }], storeProviderId: 'kimi', oauthProviderId: 'kimi', localCliSyncSupported: true },
  { id: 'deepseek_harness', label: 'DeepSeek', summary: 'DeepSeek Harness', harnesses: [{ id: 'deepseek_harness' }], storeProviderId: 'deepseek', oauthProviderId: 'deepseek', localCliSyncSupported: true },
  { id: 'ark_cli', label: '火山方舟 Ark', summary: 'Ark CLI / Volc SSO', harnesses: [{ id: 'ark_cli' }], storeProviderId: 'doubao', oauthProviderId: 'doubao', localCliSyncSupported: true },
  { id: 'doubao_cli', label: '豆包 CLI', summary: 'Doubao CLI', harnesses: [{ id: 'doubao_cli' }], storeProviderId: 'doubao-cli', cliLoginSupported: true, localCliSyncSupported: true },
  { id: 'workbuddy_cli', label: 'WorkBuddy Code CLI', summary: 'WorkBuddy CLI / ACP', harnesses: [{ id: 'workbuddy_cli' }], storeProviderId: 'workbuddy-cli', cliLoginSupported: true },
]

export const ACCOUNT_MANAGED_HARNESS_IDS: ReadonlySet<string> = new Set(
  BUILTIN_NATIVE_ACCOUNTS.flatMap(account => account.harnesses.map(harness => harness.id)),
)

export function findNativeAccountForOAuthProvider(providerAuthId: string): NativeAccountDirectoryItem | undefined {
  const normalized = String(providerAuthId || '').trim().toLowerCase()
  if (!normalized) return undefined
  return BUILTIN_NATIVE_ACCOUNTS.find(item => item.oauthProviderId === normalized)
}

export function getAntigravityUsage(signal?: AbortSignal): Promise<AntigravityUsageResult> {
  return requestApiJson(getActiveApiBase(), '/api/harness-auth/antigravity/usage', {
    method: 'GET',
    cache: 'no-store',
    signal,
  }) as Promise<AntigravityUsageResult>
}

export function listLocalNativeAccounts(signal?: AbortSignal): Promise<{ accounts: LocalCliAccountStatus[] }> {
  return requestApiJson(getActiveApiBase(), '/api/harness-auth/local-accounts', {
    method: 'GET',
    cache: 'no-store',
    signal,
  }) as Promise<{ accounts: LocalCliAccountStatus[] }>
}

export function getLocalNativeAccount(targetId: string, signal?: AbortSignal): Promise<LocalCliAccountStatus> {
  return requestApiJson(getActiveApiBase(), `/api/harness-auth/local-accounts/${encodeURIComponent(targetId)}`, {
    method: 'GET',
    cache: 'no-store',
    signal,
  }) as Promise<LocalCliAccountStatus>
}

export function getLocalCodexQuota(signal?: AbortSignal): Promise<LocalCodexQuotaResult> {
  return requestApiJson(getActiveApiBase(), '/api/harness-auth/local-accounts/codex/quota', {
    method: 'GET',
    cache: 'no-store',
    signal,
  }) as Promise<LocalCodexQuotaResult>
}

export function importLocalCliAccount(targetId: string): Promise<LocalCliSyncResult> {
  return requestApiJson(getActiveApiBase(), `/api/harness-auth/local-accounts/${encodeURIComponent(targetId)}/import-local`, {
    method: 'POST',
    cache: 'no-store',
  }) as Promise<LocalCliSyncResult>
}

export function syncLocalCliCredentials(targetId: string, accountId?: string): Promise<LocalCliSyncResult> {
  return requestApiJson(getActiveApiBase(), `/api/harness-auth/local-accounts/${encodeURIComponent(targetId)}/sync-local`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ accountId: accountId || null }),
    cache: 'no-store',
  }) as Promise<LocalCliSyncResult>
}

export function applyLocalCliAccount(targetId: string, accountId?: string): Promise<LocalCliSyncResult> {
  return requestApiJson(getActiveApiBase(), `/api/harness-auth/local-accounts/${encodeURIComponent(targetId)}/apply`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ accountId: accountId || null }),
    cache: 'no-store',
  }) as Promise<LocalCliSyncResult>
}

export function startLocalCliLogin(targetId: string): Promise<LocalCliLoginResult> {
  return requestApiJson(getActiveApiBase(), `/api/harness-auth/local-accounts/${encodeURIComponent(targetId)}/login`, {
    method: 'POST',
    cache: 'no-store',
  }) as Promise<LocalCliLoginResult>
}
