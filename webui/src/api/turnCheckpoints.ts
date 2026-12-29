import { readActiveApiBase, requestApiJson } from './http'

export type TurnCheckpointSummary = {
  checkpoint_id: string
  turn_id: string
  session_id: string
  before_tree: string
  after_tree: string
  created_at: number | string
  working_path?: string
  files?: string[]
}

export type TurnCheckpointFileChange = {
  path: string
  change_type: 'modified' | 'added' | 'deleted' | 'conflict' | (string & {})
  conflict?: boolean
  conflict_reason?: string
  status?: string
  reason?: string
}

export type TurnCheckpointPreviewResult = {
  checkpoint_id: string
  can_restore: boolean
  changes: TurnCheckpointFileChange[]
  conflicts: TurnCheckpointFileChange[]
}

export type TurnCheckpointRestoreResult = {
  checkpoint_id: string
  restored: string[]
  deleted: string[]
  conflicts: TurnCheckpointFileChange[]
  skipped: string[]
}

export type TurnCheckpointRequestOptions = {
  graphId?: string
  sessionId?: string
  signal?: AbortSignal
}

function buildCheckpointUrl(
  nodeId: string,
  suffix = '',
  query: Record<string, string | undefined> = {},
  paths?: readonly string[],
): string {
  const encodedNodeId = encodeURIComponent(String(nodeId || '').trim())
  if (!encodedNodeId) throw new Error('nodeId is required for turn checkpoints')
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(query)) {
    const trimmed = String(value ?? '').trim()
    if (trimmed) params.set(key, trimmed)
  }
  if (paths?.length) {
    for (const path of paths) {
      const trimmed = String(path || '').trim()
      if (trimmed) params.append('path', trimmed)
    }
  }
  const base = `/api/nodes/instances/${encodedNodeId}/checkpoints${suffix}`
  const qs = params.toString()
  return qs ? `${base}?${qs}` : base
}

export async function listTurnCheckpoints(
  nodeId: string,
  options: TurnCheckpointRequestOptions = {},
): Promise<TurnCheckpointSummary[]> {
  const url = buildCheckpointUrl(nodeId, '', {
    graph_id: options.graphId,
    session_id: options.sessionId,
  })
  const payload = await requestApiJson(readActiveApiBase(), url, { signal: options.signal })
  const items = Array.isArray(payload) ? payload : (payload as { checkpoints?: unknown })?.checkpoints
  if (!Array.isArray(items)) return []
  return items as TurnCheckpointSummary[]
}

export async function previewTurnCheckpoint(
  nodeId: string,
  checkpointId: string,
  options: TurnCheckpointRequestOptions & { paths?: readonly string[] } = {},
): Promise<TurnCheckpointPreviewResult> {
  const encodedId = encodeURIComponent(String(checkpointId || '').trim())
  if (!encodedId) throw new Error('checkpointId is required to preview a turn checkpoint')
  const url = buildCheckpointUrl(
    nodeId,
    `/${encodedId}/preview`,
    { graph_id: options.graphId, session_id: options.sessionId },
    options.paths,
  )
  return requestApiJson(readActiveApiBase(), url, {
    signal: options.signal,
  }) as Promise<TurnCheckpointPreviewResult>
}

export async function restoreTurnCheckpoint(
  nodeId: string,
  checkpointId: string,
  paths?: readonly string[],
  options: TurnCheckpointRequestOptions = {},
): Promise<TurnCheckpointRestoreResult> {
  const encodedId = encodeURIComponent(String(checkpointId || '').trim())
  if (!encodedId) throw new Error('checkpointId is required to restore a turn checkpoint')
  const url = buildCheckpointUrl(nodeId, `/${encodedId}/restore`, {
    graph_id: options.graphId,
    session_id: options.sessionId,
  })
  const body: Record<string, unknown> = {}
  if (paths && paths.length > 0) {
    body.paths = [...paths]
  }
  return requestApiJson(readActiveApiBase(), url, {
    method: 'POST',
    body: JSON.stringify(body),
    signal: options.signal,
  }) as Promise<TurnCheckpointRestoreResult>
}
