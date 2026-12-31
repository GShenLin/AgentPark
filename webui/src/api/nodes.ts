import type {
  MessageEnvelope,
  NodeConfigChangeResponse,
  NodeInfo,
  NodeInstanceConfig,
  NodeInstanceConfigListResponse,
  NodeInstanceState,
  NodeRunStatus,
  NodeTemplate,
  NodeTemplateContext,
  PendingNodeInput,
} from '../apiTypes'
import { apiFetch } from './http'

export async function listNodes(): Promise<NodeInfo[]> {
  const res = await apiFetch('/api/nodes')
  return (res.nodes || []) as NodeInfo[]
}

export async function getNodeTemplate(
  typeId: string,
  context: NodeTemplateContext = {},
  options: { signal?: AbortSignal } = {},
): Promise<NodeTemplate> {
  const params = new URLSearchParams()
  const providerId = String(context.providerId || '').trim()
  if (context.forCreationDefaults) params.set('for_creation_defaults', 'true')
  if (context.forPreset) params.set('for_preset', 'true')
  if (providerId) params.set('provider_id', providerId)
  if (context.nodeId) {
    params.set('node_id', context.nodeId)
    if (context.graphId) params.set('graph_id', context.graphId)
    if (context.workingPath !== undefined) params.set('working_path', context.workingPath)
    if (context.remoteEnabled !== undefined) params.set('remote_enabled', String(context.remoteEnabled))
  }
  const query = params.toString()
  return apiFetch(
    `/api/nodes/templates/${encodeURIComponent(typeId)}${query ? `?${query}` : ''}`,
    { signal: options.signal },
  ) as Promise<NodeTemplate>
}

export async function createNodeInstance(
  nodeId: string,
  typeId: string,
  name: string,
  graphId: string,
  ui?: { grid_x: number; grid_y: number; width?: number; height?: number },
): Promise<{
  ok: boolean
  node_id: string
  type_id: string
  graph_id: string
  config_path: string
  ui: { grid_x: number; grid_y: number; width?: number; height?: number }
}> {
  return apiFetch('/api/nodes/instances', {
    method: 'POST',
    body: JSON.stringify({
      node_id: nodeId,
      type_id: typeId,
      name,
      graph_id: graphId,
      ui,
    }),
  })
}

export async function deleteNodeInstance(
  nodeId: string,
  graphId: string,
): Promise<{ ok: boolean; node_id: string; graph_id: string; undo_token?: string | null }> {
  return apiFetch(`/api/nodes/instances/${encodeURIComponent(nodeId)}?graph_id=${encodeURIComponent(graphId)}`, {
    method: 'DELETE',
  })
}

export async function renameNodeInstance(
  nodeId: string,
  graphId: string,
  displayName: string,
): Promise<{ ok: boolean; node_id: string; DisplayName: string; graph_id: string; type_id: string; config_path: string }> {
  return apiFetch(`/api/nodes/instances/${encodeURIComponent(nodeId)}/rename?graph_id=${encodeURIComponent(graphId)}`, {
    method: 'POST',
    body: JSON.stringify({ DisplayName: displayName }),
  })
}

export async function cloneNodeInstance(
  nodeId: string,
  sourceGraphId: string,
  newNodeId: string,
  newName?: string,
  ui?: { grid_x: number; grid_y: number; width?: number; height?: number },
  targetGraphId?: string,
): Promise<{
  ok: boolean
  source_node_id: string
  node_id: string
  graph_id: string
  type_id: string
  config_path: string
  ui: { grid_x: number; grid_y: number; width?: number; height?: number }
}> {
  return apiFetch(`/api/nodes/instances/${encodeURIComponent(nodeId)}/clone?graph_id=${encodeURIComponent(sourceGraphId)}`, {
    method: 'POST',
    body: JSON.stringify({
      new_node_id: newNodeId,
      new_name: newName,
      ui,
      target_graph_id: targetGraphId,
    }),
  })
}

export async function openNodeInstanceNodeFolder(
  nodeId: string,
  graphId: string,
): Promise<{ ok: boolean; node_id: string; graph_id: string; path: string; source: 'node_folder' }> {
  return apiFetch(
    `/api/nodes/instances/${encodeURIComponent(nodeId)}/open-node-folder?graph_id=${encodeURIComponent(graphId)}`,
    { method: 'POST' },
  )
}

export async function openNodeInstanceWorkFolder(
  nodeId: string,
  graphId: string,
): Promise<{ ok: boolean; node_id: string; graph_id: string; path: string; source: 'work_folder' }> {
  return apiFetch(
    `/api/nodes/instances/${encodeURIComponent(nodeId)}/open-work-folder?graph_id=${encodeURIComponent(graphId)}`,
    { method: 'POST' },
  )
}

export async function clearNodeInstanceMemory(
  nodeId: string,
  graphId: string,
): Promise<{ ok: boolean; node_id: string; graph_id: string; cleared_files: number; cleared_summary_fields?: string[] }> {
  return apiFetch(
    `/api/nodes/instances/${encodeURIComponent(nodeId)}/clear-memory?graph_id=${encodeURIComponent(graphId)}`,
    { method: 'POST' },
  )
}

export async function listNodeInstanceConfigs(
  graphId: string,
  sinceVersion = 0,
  view: 'full' | 'board' = 'full',
): Promise<NodeInstanceConfigListResponse> {
  const query = new URLSearchParams({ graph_id: graphId })
  if (sinceVersion > 0) query.set('since_version', String(Math.floor(sinceVersion)))
  query.set('view', view)
  const res = await apiFetch(`/api/nodes/instances/configs?${query.toString()}`)
  return {
    nodes: (res.nodes || []) as NodeInstanceConfig[],
    node_ids: Array.isArray(res.node_ids) ? res.node_ids.map((item: unknown) => String(item)) : undefined,
    version: Number(res.version || 0),
    partial: !!res.partial,
    view: res.view === 'board' ? 'board' : 'full',
  }
}

export async function getNodeInstanceConfig(
  nodeId: string,
  graphId: string,
  options: { signal?: AbortSignal } = {},
): Promise<{ node: NodeInstanceConfig; version: number }> {
  const res = await apiFetch(
    `/api/nodes/instances/${encodeURIComponent(nodeId)}/config?graph_id=${encodeURIComponent(graphId)}&view=editor`,
    { signal: options.signal },
  )
  return {
    node: res.node as NodeInstanceConfig,
    version: Number(res.version || 0),
  }
}

export async function updateNodeInstanceConfig(
  nodeId: string,
  payload: {
    fields?: Record<string, unknown>
    clear_fields?: string[]
    schema?: Record<string, any>
    ui?: { grid_x: number; grid_y: number; width?: number; height?: number }
  },
  graphId: string,
): Promise<NodeConfigChangeResponse> {
  return apiFetch(`/api/nodes/instances/${encodeURIComponent(nodeId)}/config?graph_id=${encodeURIComponent(graphId)}`, {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export async function setNodeInstanceVisibility(
  nodeId: string,
  graphId: string,
  privateNode: boolean,
): Promise<{ ok: boolean; graph_id: string; node_id: string; private: boolean; changed: boolean }> {
  return apiFetch(`/api/nodes/instances/${encodeURIComponent(nodeId)}/visibility?graph_id=${encodeURIComponent(graphId)}`, {
    method: 'PATCH',
    body: JSON.stringify({ private: privateNode }),
  })
}

export async function setNodeInstanceState(
  nodeId: string,
  state: NodeInstanceState,
  graphId: string,
): Promise<{ ok: boolean; state: NodeInstanceState }> {
  return apiFetch(`/api/nodes/instances/${encodeURIComponent(nodeId)}/state?graph_id=${encodeURIComponent(graphId)}`, {
    method: 'POST',
    body: JSON.stringify({ state }),
  })
}

export async function controlNodeInstance(
  nodeId: string,
  action: 'start' | 'stop' | 'send_input' | 'stop_tool_call',
  graphId: string,
  extraPayload: Record<string, unknown> = {},
): Promise<{ ok: boolean; state: NodeInstanceState }> {
  return apiFetch(`/api/nodes/instances/${encodeURIComponent(nodeId)}/control?graph_id=${encodeURIComponent(graphId)}`, {
    method: 'POST',
    body: JSON.stringify({ action, ...extraPayload }),
  })
}

export async function stopNodeToolCall(
  nodeId: string,
  graphId: string,
  callId: string,
  reason?: string,
): Promise<{ ok: boolean; state: NodeInstanceState; call_id: string }> {
  const cleanReason = String(reason || '').trim()
  const payload: Record<string, unknown> = { call_id: callId }
  if (cleanReason) {
    payload.reason = cleanReason
  }
  return controlNodeInstance(nodeId, 'stop_tool_call', graphId, payload) as Promise<{
    ok: boolean
    state: NodeInstanceState
    call_id: string
  }>
}

export async function sendNodeInteractiveInput(
  nodeId: string,
  graphId: string,
  payload: {
    session_id: string
    text?: string
    append_newline?: boolean
    send_eof?: boolean
    send_ctrl_c?: boolean
  },
): Promise<{ ok: boolean }> {
  return controlNodeInstance(nodeId, 'send_input', graphId, payload) as Promise<{ ok: boolean }>
}

export async function enqueueNodeInstancePending(
  nodeId: string,
  input: PendingNodeInput,
  graphId: string,
): Promise<{ ok: boolean; pending_count: number }> {
  return apiFetch(`/api/nodes/instances/${encodeURIComponent(nodeId)}/pending?graph_id=${encodeURIComponent(graphId)}`, {
    method: 'POST',
    body: JSON.stringify(input),
  })
}

export async function popNodeInstancePending(
  nodeId: string,
  graphId: string,
): Promise<{ ok: boolean; item: PendingNodeInput | null }> {
  return apiFetch(`/api/nodes/instances/${encodeURIComponent(nodeId)}/pending/pop?graph_id=${encodeURIComponent(graphId)}`, {
    method: 'POST',
    body: JSON.stringify({}),
  })
}

export async function runNode(
  nodeId: string,
  input: string | MessageEnvelope,
  context?: Record<string, unknown>,
): Promise<{ output: string; message?: MessageEnvelope }> {
  return apiFetch('/api/nodes/run', {
    method: 'POST',
    body: JSON.stringify({ node_id: nodeId, input, context }),
  })
}

export async function startNodeRun(
  nodeId: string,
  input: string | MessageEnvelope,
  context?: Record<string, unknown>,
): Promise<{ run_id: string }> {
  return apiFetch('/api/nodes/run_async', {
    method: 'POST',
    body: JSON.stringify({ node_id: nodeId, input, context }),
  })
}

export async function getNodeRun(
  runId: string,
): Promise<{ status: NodeRunStatus; output?: string; message?: MessageEnvelope; error?: string }> {
  return apiFetch(`/api/nodes/run/${encodeURIComponent(runId)}`)
}

export async function stopNodeRun(runId: string): Promise<{ status: NodeRunStatus }> {
  return apiFetch(`/api/nodes/run/${encodeURIComponent(runId)}/stop`, { method: 'POST' })
}

export async function moveNodeInstance(
  nodeId: string,
  sourceGraphId: string,
  targetGraphId: string,
): Promise<{
  ok: boolean
  node_id: string
  source_graph_id: string
  target_graph_id: string
  config_path: string
  ui: { grid_x: number; grid_y: number; width?: number; height?: number }
  removed_output_routes: number
  moved_node_note: boolean
  moved_event_handlers: number
}> {
  const query = new URLSearchParams({ graph_id: sourceGraphId })
  return apiFetch(`/api/nodes/instances/${encodeURIComponent(nodeId)}/move?${query.toString()}`, {
    method: 'POST',
    body: JSON.stringify({ target_graph_id: targetGraphId }),
  })
}
