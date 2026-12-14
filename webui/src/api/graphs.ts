import type { GraphConfig, GraphInfo, MessageEnvelope } from '../apiTypes'
import { apiFetch, readActiveApiBase } from './http'

export async function listGraphs(): Promise<GraphInfo[]> {
  const res = await apiFetch('/api/graphs')
  return (res.graphs || []) as GraphInfo[]
}

export async function loadGraph(graphId: string, options?: { ifVersion?: number }): Promise<GraphConfig> {
  const query = new URLSearchParams()
  const ifVersion = Number(options?.ifVersion || 0)
  if (ifVersion > 0) query.set('if_version', String(Math.floor(ifVersion)))
  const suffix = query.toString() ? `?${query.toString()}` : ''
  const res = await apiFetch(`/api/graphs/${encodeURIComponent(graphId)}${suffix}`)
  return res.graph as GraphConfig
}

export async function saveGraph(
  graphId: string,
  graph: GraphConfig,
  options?: { saveReason?: string; sourceGraphId?: string; preserveName?: boolean },
): Promise<GraphInfo> {
  const graphPayload: Partial<GraphConfig> = { ...graph }
  if (options?.preserveName) delete graphPayload.name
  const body: Record<string, unknown> = { graph: graphPayload }
  const saveReason = String(options?.saveReason || '').trim()
  if (saveReason) body.save_reason = saveReason
  const sourceGraphId = String(options?.sourceGraphId || '').trim()
  if (sourceGraphId) body.source_graph_id = sourceGraphId
  const res = await apiFetch(`/api/graphs/${encodeURIComponent(graphId)}`, {
    method: 'POST',
    body: JSON.stringify(body),
  })
  return res.graph as GraphInfo
}

export async function deleteGraph(
  graphId: string,
): Promise<{ ok: boolean; graph_id: string; deleted: boolean; undo_token?: string | null }> {
  return apiFetch(`/api/graphs/${encodeURIComponent(graphId)}`, { method: 'DELETE' })
}

export async function renameGraph(graphId: string, name: string): Promise<Pick<GraphInfo, 'id' | 'name'>> {
  return apiFetch(`/api/graphs/${encodeURIComponent(graphId)}/name`, {
    method: 'PATCH',
    body: JSON.stringify({ name }),
  })
}

export async function openGraphFolder(graphId: string): Promise<void> {
  await apiFetch(`/api/graphs/${encodeURIComponent(graphId)}/open-folder`, { method: 'POST' })
}

export async function setGraphVisibility(
  graphId: string,
  privateGraph: boolean,
): Promise<{ ok: boolean; graph_id: string; private: boolean }> {
  return apiFetch(`/api/graphs/${encodeURIComponent(graphId)}/visibility`, {
    method: 'PATCH',
    body: JSON.stringify({ private: privateGraph }),
  })
}

export async function startGraphRunner(graphId: string): Promise<{ ok: boolean; graph_id: string }> {
  return apiFetch(`/api/graphs/${encodeURIComponent(graphId)}/runner/start`, { method: 'POST' })
}

export function appEventsStreamUrl(): string {
  return `${readActiveApiBase()}/api/app/events/stream`
}

export async function emitGraph(
  graphId: string,
  fromId: string,
  payload: string | MessageEnvelope,
  sessionId?: string,
  traceId?: string,
): Promise<{ ok: boolean; queued: boolean; trace_id?: string; output?: string; session_title?: string }> {
  return apiFetch(`/api/graphs/${encodeURIComponent(graphId)}/emit`, {
    method: 'POST',
    body: JSON.stringify({ from_id: fromId, payload, session_id: sessionId, trace_id: traceId }),
  })
}

export async function getStartupGraphConfig(): Promise<{ graph_id: string; graph_name: string }> {
  return apiFetch('/api/graphs/startup/config')
}

export async function setStartupGraphConfig(
  graphId: string,
  graphName?: string,
): Promise<{ ok: boolean; graph_id: string; graph_name: string }> {
  return apiFetch('/api/graphs/startup/config', {
    method: 'POST',
    body: JSON.stringify({ graph_id: graphId, graph_name: graphName }),
  })
}
