import { readActiveApiBase, requestApiJson } from './http'

export type McpServerLifecycleState = 'configured' | 'starting' | 'ready' | 'failed' | 'stopped'

export type McpServerStatusItem = {
  name: string
  state: McpServerLifecycleState | (string & {})
  transport: string
  tool_count: number
  diagnostics: string[]
  updated_at: string
  active_sessions?: number
  metadata?: Record<string, unknown>
}

export type McpStatusSnapshot = {
  servers: McpServerStatusItem[]
  pool_active_sessions: number
  updated_at: string
}

function normalizeServerItem(nameFallback: string, raw: unknown): McpServerStatusItem | null {
  if (!raw || typeof raw !== 'object') return null
  const record = raw as Record<string, unknown>
  const name = String(record.name ?? nameFallback).trim()
  if (!name) return null
  const diagnostics = Array.isArray(record.diagnostics)
    ? record.diagnostics.map((item) => String(item ?? '').trim()).filter(Boolean)
    : []
  const activeSessions = typeof record.active_sessions === 'number' && Number.isFinite(record.active_sessions)
    ? Math.max(0, Math.floor(record.active_sessions))
    : undefined
  return {
    name,
    state: String(record.state || 'configured').trim().toLowerCase() || 'configured',
    transport: String(record.transport || '').trim(),
    tool_count: Math.max(0, Number(record.tool_count || 0) || 0),
    diagnostics,
    updated_at: String(record.updated_at || '').trim(),
    ...(activeSessions !== undefined ? { active_sessions: activeSessions } : {}),
    ...(record.metadata && typeof record.metadata === 'object' && !Array.isArray(record.metadata)
      ? { metadata: record.metadata as Record<string, unknown> }
      : {}),
  }
}

export function normalizeMcpStatusSnapshot(payload: unknown): McpStatusSnapshot {
  if (!payload || typeof payload !== 'object') {
    throw new Error('Invalid MCP status payload')
  }
  const record = payload as Record<string, unknown>
  const rawServers = record.servers
  const servers: McpServerStatusItem[] = []

  if (Array.isArray(rawServers)) {
    for (const item of rawServers) {
      const normalized = normalizeServerItem('', item)
      if (normalized) servers.push(normalized)
    }
  } else if (rawServers && typeof rawServers === 'object') {
    for (const [name, item] of Object.entries(rawServers as Record<string, unknown>)) {
      const normalized = normalizeServerItem(name, item)
      if (normalized) servers.push(normalized)
    }
  }

  servers.sort((left, right) => left.name.localeCompare(right.name))
  const poolObj = record.pool && typeof record.pool === 'object' ? record.pool as Record<string, unknown> : null
  const stdioPoolObj = record.stdio_pool && typeof record.stdio_pool === 'object'
    ? record.stdio_pool as Record<string, unknown>
    : null
  const poolSessionsRaw = record.pool_active_sessions
    ?? poolObj?.active_sessions
    ?? stdioPoolObj?.active_sessions
    ?? 0
  const poolActiveSessions = Math.max(0, Number(poolSessionsRaw || 0) || 0)

  return {
    servers,
    pool_active_sessions: poolActiveSessions,
    updated_at: String(record.updated_at ?? record.generated_at ?? '').trim(),
  }
}

export async function fetchMcpStatus(signal?: AbortSignal): Promise<McpStatusSnapshot> {
  const payload = await requestApiJson(readActiveApiBase(), '/api/mcp/status', { signal })
  return normalizeMcpStatusSnapshot(payload)
}
