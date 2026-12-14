import type {
  AgentProfile,
  AgentProfileEditorPayload,
  AgentProfileListResponse,
  AgentProfileLoadResponse,
  GraphConfig,
  GraphProfile,
  GraphProfileListResponse,
} from '../apiTypes'
import { apiFetch } from './http'

export async function getAgentProfileCatalog(): Promise<AgentProfileListResponse> {
  return apiFetch('/api/profiles/agents')
}

export async function listAgentProfiles(): Promise<AgentProfile[]> {
  return (await getAgentProfileCatalog()).profiles
}

export async function createAgentProfileFolder(name: string): Promise<{ name: string }> {
  return apiFetch('/api/profiles/agent-folders', { method: 'POST', body: JSON.stringify({ name }) })
}

export async function createAgentProfile(name: string): Promise<{ ok: boolean; profile: AgentProfile }> {
  return apiFetch('/api/profiles/agents', { method: 'POST', body: JSON.stringify({ name }) })
}

export async function updateAgentProfile(
  profileId: string,
  payload: AgentProfileEditorPayload,
): Promise<{ ok: boolean; profile: AgentProfile }> {
  return apiFetch(`/api/profiles/agents/${encodeURIComponent(profileId)}`, {
    method: 'PUT',
    body: JSON.stringify(payload),
  })
}

export async function saveAgentProfileFromNode(payload: {
  graph_id: string
  node_id: string
  profile_id: string
  profile_name?: string
}): Promise<{ ok: boolean; profile: AgentProfile }> {
  return apiFetch('/api/profiles/agents/from-node', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export async function createNodeFromAgentProfile(
  profileId: string,
  payload: {
    graph_id: string
    node_id: string
    name?: string
    project_starter?: boolean
    ui?: { grid_x: number; grid_y: number; width?: number; height?: number }
  },
  draft?: AgentProfileEditorPayload,
): Promise<{
  ok: boolean
  node_id: string
  type_id: string
  graph_id: string
  config_path: string
  ui: { grid_x: number; grid_y: number; width?: number; height?: number }
}> {
  const action = draft ? 'create-from-draft' : 'create'
  return apiFetch(`/api/profiles/agents/${encodeURIComponent(profileId)}/${action}`, {
    method: 'POST',
    body: JSON.stringify(draft ? { node: payload, draft } : payload),
  })
}

export async function loadAgentProfileIntoNode(
  profileId: string,
  payload: {
    graph_id: string
    node_id: string
  },
): Promise<AgentProfileLoadResponse> {
  return apiFetch(`/api/profiles/agents/${encodeURIComponent(profileId)}/load`, {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export async function deleteAgentProfile(
  profileId: string,
): Promise<{ ok: boolean; profile_id: string; deleted: boolean }> {
  return apiFetch(`/api/profiles/agents/${encodeURIComponent(profileId)}`, { method: 'DELETE' })
}

export async function listGraphProfiles(): Promise<GraphProfile[]> {
  const res = await apiFetch('/api/profiles/graphs') as GraphProfileListResponse
  return res.profiles || []
}

export async function saveGraphProfileFromGraph(payload: {
  graph_id: string
  profile_id: string
  profile_name?: string
}): Promise<{ ok: boolean; profile: GraphProfile }> {
  return apiFetch('/api/profiles/graphs/from-graph', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export async function deleteGraphProfile(
  profileId: string,
): Promise<{ ok: boolean; profile_id: string; deleted: boolean }> {
  return apiFetch(`/api/profiles/graphs/${encodeURIComponent(profileId)}`, { method: 'DELETE' })
}

export async function createGraphFromProfile(
  profileId: string,
  graphId: string,
): Promise<{ ok: boolean; graph: GraphConfig; profile: GraphProfile }> {
  return apiFetch(`/api/profiles/graphs/${encodeURIComponent(profileId)}/create`, {
    method: 'POST',
    body: JSON.stringify({ graph_id: graphId }),
  })
}
