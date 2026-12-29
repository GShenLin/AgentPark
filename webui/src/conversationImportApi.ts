import { requestApiJson } from './api'

export type ConversationSource = { id: string; available: boolean; mode: 'local' | 'desktop' | 'file'; reason?: string; detail?: string }
export type SourceConversation = { id: string; title: string; available: boolean; reason?: string }
export type ImportItem = { source_id: string; provider: string; title: string; message_count: number;
  branch_count: number; non_text_messages: number; scope: string; forgotten?: number; excluded_records?: number;
  attachment_count: number; attachment_bytes: number }
export type ImportPreview = { preview_id: string; conversations: ImportItem[]; expires_in_seconds: number }
export type ImportResult = { saved: string[]; skipped: string[]; forgotten: string[]; saved_messages: number; copied_attachments: number; attachment_bytes: number }
export type ImportSelection = { source: string; ids?: string[]; source_graph?: string; conversations?: Record<string, unknown>[] }
export type ExportConversation = SourceConversation & { raw: Record<string, unknown> }
export type ResumedImportSession = {
  session_id: string
  session_dir: string
  title: string
  import_id: string
  provider: string
  conversation_id: string
  imported_message_count: number
  compacted_until_id: string
  summary: string
  summary_source: string
}

const path = (graph: string, node: string) => `/api/graphs/${encodeURIComponent(graph)}/nodes/${encodeURIComponent(node)}/conversation-imports`
export const listConversationSources = (base: string): Promise<{ sources: ConversationSource[] }> =>
  requestApiJson(base, '/api/conversation-sources')
export const listLocalConversations = (base: string, source: string): Promise<{ conversations: SourceConversation[] }> =>
  requestApiJson(base, `/api/conversation-sources/${encodeURIComponent(source)}/conversations`)
export const previewConversationImport = (base: string, graph: string, node: string, selection: ImportSelection): Promise<ImportPreview> =>
  requestApiJson(base, `${path(graph, node)}/preview`, { method: 'POST', body: JSON.stringify(selection) })
export const commitConversationImport = (base: string, graph: string, node: string, previewId: string): Promise<ImportResult> =>
  requestApiJson(base, path(graph, node), { method: 'POST', body: JSON.stringify({ preview_id: previewId }) })
export const listImportedConversations = (base: string, graph: string, node: string): Promise<{ conversations: ImportItem[] }> =>
  requestApiJson(base, path(graph, node))
export const readImportedConversation = (base: string, graph: string, node: string, id: string, offset: number):
  Promise<{ content: string; next_offset: number | null; total_characters: number }> =>
  requestApiJson(base, `${path(graph, node)}/${encodeURIComponent(id)}?offset=${offset}`)
export const resumeImportedConversation = (
  base: string,
  graph: string,
  node: string,
  sourceId: string,
  options?: { title?: string; session_id?: string },
): Promise<ResumedImportSession> =>
  requestApiJson(base, `${path(graph, node)}/${encodeURIComponent(sourceId)}/resume`, {
    method: 'POST',
    body: JSON.stringify(options ?? {}),
  })
export const discardImportPreview = (base: string, graph: string, node: string, id: string) =>
  requestApiJson(base, `${path(graph, node)}/preview/${id}`, { method: 'DELETE' })

export function parseConversationExport(text: string, provider: 'chatgpt_file' | 'claude_file'): ExportConversation[] {
  const data: unknown = JSON.parse(text)
  if (!Array.isArray(data) || !data.length) throw new Error('Expected a non-empty conversations JSON array')
  const seen = new Set<string>()
  return data.map((entry: unknown) => {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) throw new Error('Invalid conversation object')
    const raw = entry as Record<string, unknown>
    const id = provider === 'chatgpt_file' ? raw.id ?? raw.conversation_id : raw.uuid
    const title = provider === 'chatgpt_file' ? raw.title : raw.name
    if (typeof id !== 'string' || !id || typeof title !== 'string' || !title.trim()) throw new Error('Conversation is missing an ID or title')
    if (seen.has(id)) throw new Error(`Duplicate conversation ID: ${id}`)
    seen.add(id)
    return { id, title, available: true, raw }
  })
}
