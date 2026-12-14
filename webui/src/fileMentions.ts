import { getActiveApiBase, requestApiJson } from './api'
import type { SkillTarget } from './skillMentions'

export const fileMentionNodeTypes = new Set(['agent_node', 'codex_node', 'claude_node', 'acp_agent_node'])

export type FileChoice = { path: string; relative_path: string; name: string }
export type FileSearchResult = {
  root: string
  files: FileChoice[]
  indexing: boolean
  truncated: boolean
  indexed_count: number
  error: string | null
}

export function listNodeFileChoices(target: SkillTarget, query: string, signal: AbortSignal): Promise<FileSearchResult> {
  const params = new URLSearchParams({ graph_id: target.graphId, query })
  if (target.sessionId) params.set('session_id', target.sessionId)
  return requestApiJson(getActiveApiBase(), `/api/nodes/instances/${encodeURIComponent(target.nodeId)}/file-choices?${params}`, { signal })
}

export function mentionAt(text: string, start: number, end = start) {
  if (start !== end) return null
  const match = /(?:^|[^A-Za-z0-9_./%+@＠\\-])[@＠]([\p{L}\p{N}_.\/\\-]*)$/u.exec(text.slice(0, start))
  if (!match) return null
  const suffix = /^[\p{L}\p{N}_.\/\\-]*/u.exec(text.slice(start))![0]
  return { query: match[1]!, start: start - match[1]!.length - 1, end: start + suffix.length }
}

export function fileMentionText(path: string): string {
  // Markdown code spans preserve spaces, backslashes and punctuation literally.
  const longest = Math.max(0, ...(path.match(/`+/g) ?? []).map(run => run.length))
  const delimiter = '`'.repeat(longest + 1)
  return `@${delimiter} ${path} ${delimiter} `
}

export type FileMentionPart = { text: string; path?: string; name?: string }

/** Recognize the exact serialized references used by drafts and outgoing messages. */
export function fileMentionParts(text: string): FileMentionPart[] {
  const parts: FileMentionPart[] = []
  const pattern = /@(`+) ([\s\S]*?) \1(?!`)/g
  let offset = 0
  for (const match of text.matchAll(pattern)) {
    const path = match[2]!
    if (!/^(?:[A-Za-z]:[\\/]|\/|\\\\)/.test(path) || fileMentionText(path).slice(0, -1) !== match[0]) continue
    if (match.index > offset) parts.push({ text: text.slice(offset, match.index) })
    const names = path.split(/[\\/]/)
    parts.push({ text: match[0], path, name: names[names.length - 1] || path })
    offset = match.index + match[0].length
  }
  if (offset < text.length) parts.push({ text: text.slice(offset) })
  return parts
}
