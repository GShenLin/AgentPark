import { getActiveApiBase, requestApiJson } from './api'
import { knowledgeRequest } from './knowledgeApi'

export type KnowledgeOption = {
  value: string; label: string; kind: string; description: string; effective: string
}
export const loadKnowledgeOptions = () => knowledgeRequest<{ options: KnowledgeOption[] }>('/options')

function graphPath(graphId: string) { return `/api/graphs/${encodeURIComponent(graphId)}/knowledge` }
export const loadGraphKnowledge = (graphId: string): Promise<{ knowledge_ids: string[] }> =>
  requestApiJson(getActiveApiBase(), graphPath(graphId))
export const saveGraphKnowledge = (graphId: string, expected: string[], selected: string[]): Promise<{ knowledge_ids: string[] }> =>
  requestApiJson(getActiveApiBase(), graphPath(graphId), {
    method: 'PUT', body: JSON.stringify({ expected_knowledge_ids: expected, knowledge_ids: selected }),
  })
