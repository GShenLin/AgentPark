import { getActiveApiBase, requestApiJson, type MessageEnvelope } from './api'
import { knowledgeRequest, type KnowledgeLibrary } from './knowledgeApi'

export type DepositTurn = { id: string; created_at: string; complete: boolean; text: string;
  message_count: number; new_messages: number; entries: string[] }
export type DepositPreview = { epoch: string; revision: string; turns: DepositTurn[]; marked_messages: number;
  new_messages: number; can_attach: boolean; libraries: Array<Omit<KnowledgeLibrary, 'progress'> & { mounted_from: string[] }> }
export type DepositScope = 'all' | 'latest' | 'selected' | 'time'
export type DepositCommand = { library_id: string; epoch: string; revision: string; title: string;
  scope: DepositScope; turn_ids: string[]; since?: string; until?: string; attach: boolean }
export type DepositResult = { entry_id: string | null; entry_ids: string[]; saved_messages: number;
  skipped_messages: number; index_status: string; pending_index: boolean }
export type ApplicationSource = { id: string; title: string; body: string; created_at: string; pending: number;
  provenance: { graph_id: string; node_id: string; turn_ids: string[]; records: MessageEnvelope[] };
  live_source: { graph_id: string; node_id: string } | null }
const path = (graph: string, node: string) => `/api/graphs/${encodeURIComponent(graph)}/nodes/${encodeURIComponent(node)}/knowledge-deposit`
export const previewDeposit = (graph: string, node: string, library = ''): Promise<DepositPreview> =>
  requestApiJson(getActiveApiBase(), `${path(graph, node)}?library_id=${encodeURIComponent(library)}`)
export const saveDeposit = (graph: string, node: string, command: DepositCommand): Promise<DepositResult> =>
  requestApiJson(getActiveApiBase(), path(graph, node), { method: 'POST', body: JSON.stringify(command) })
export const readApplicationSource = (library: string, entry: string) =>
  knowledgeRequest<ApplicationSource>(`/${encodeURIComponent(library)}/application-sources/${encodeURIComponent(entry)}`)
export const listApplicationSources = (library: string) =>
  knowledgeRequest<{ entries: Array<{ id: string; title: string; created_at: string; pending: number }> }>(`/${encodeURIComponent(library)}/application-sources`)

export function selectedDepositTurns(preview: DepositPreview | null, scope: DepositScope, ids: string[], since: string, until: string): DepositTurn[] {
  const complete = preview?.turns.filter(turn => turn.complete) || []
  if (scope === 'latest') return complete.slice(-1)
  if (scope === 'selected') return complete.filter(turn => ids.includes(turn.id))
  if (scope === 'time') return complete.filter(turn => Date.parse(turn.created_at) >= Date.parse(since) && Date.parse(turn.created_at) <= Date.parse(until))
  return complete
}
