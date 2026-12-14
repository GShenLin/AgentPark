import { getActiveApiBase, requestApiJson } from './api'
import type { SessionTarget } from './nodeSessionsApi'

export type AcpSessionControl = {
  id: string
  type?: 'select' | 'boolean' | 'text'
  label: string
  current: string | boolean
  options?: { value: string; label: string }[]
  setter?: string
  category?: string
}

export type AcpSlashCommand = {
  name: string
  description: string
  input_hint?: string
}

export type AcpSessionState = {
  target_id: string
  target_label?: string
  session_id: string
  capabilities?: Record<string, unknown>
  controls: AcpSessionControl[]
  commands: AcpSlashCommand[]
  session_info?: {
    title?: string
    updated_at?: string
    current_mode_id?: string
  }
  selections: Record<string, string | boolean>
  live?: boolean
}

export function getAcpSessionState(
  target: SessionTarget,
  sessionId: string,
  options: { refresh?: boolean; signal?: AbortSignal } = {},
): Promise<AcpSessionState> {
  const query = new URLSearchParams({ graph_id: target.graphId })
  if (options.refresh) query.set('refresh', 'true')
  return requestApiJson(
    getActiveApiBase(),
    `/api/nodes/instances/${encodeURIComponent(target.nodeId)}/sessions/${encodeURIComponent(sessionId)}/acp-state?${query}`,
    { signal: options.signal },
  )
}
