import { getActiveApiBase, requestApiJson, type MessageEnvelope } from './api'
import type { SkillSource } from './skillsApi'

export type SkillTarget = { graphId: string; nodeId: string; sessionId?: string }
export type SkillChoice = {
  reference: string
  name: string
  description: string
  source: SkillSource['kind'] | 'node_workspace'
  unavailable?: 'knowledge_required' | 'memory_required'
}

export async function listNodeSkillChoices(target: SkillTarget, signal: AbortSignal): Promise<SkillChoice[]> {
  const query = new URLSearchParams({ graph_id: target.graphId })
  if (target.sessionId) query.set('session_id', target.sessionId)
  const response: { skills: SkillChoice[] } = await requestApiJson(
    getActiveApiBase(), `/api/nodes/instances/${encodeURIComponent(target.nodeId)}/skill-choices?${query}`, { signal },
  )
  return response.skills
}

export function withSkillSelection(payload: string | MessageEnvelope, skills: readonly string[]): string | MessageEnvelope {
  if (!skills.length) return payload
  const message = typeof payload === 'string' ? { role: 'user', parts: [{ type: 'text' as const, text: payload }] } : payload
  return { ...message, parts: [...message.parts, { type: 'meta', meta: { requested_skills: [...skills] } }] }
}

export function skillSelectionPart(part: unknown): string[] {
  const item = part as { type?: string; meta?: { requested_skills?: unknown } } | undefined
  const names = item?.type === 'meta' ? item.meta?.requested_skills : undefined
  return Array.isArray(names) ? names.filter((name): name is string => typeof name === 'string') : []
}
