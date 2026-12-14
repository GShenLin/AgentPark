import type { MessageEnvelope, MessagePart } from '../api'
import { renderConversationMarkdown, type MarkdownFileContext } from '../components/memoryMarkdown'

export function messageText(message: MessageEnvelope) {
  return (message.parts || [])
    .filter((part): part is Extract<MessagePart, { type: 'text' }> => part.type === 'text')
    .map((part) => String(part.text || ''))
    .join('\n')
    .trim()
}

export function messageRoleClass(message: MessageEnvelope) {
  const role = String(message.role || '').toLowerCase()
  if (role.includes('user')) return 'from-user'
  if (role.includes('tool')) return 'from-tool'
  return 'from-node'
}

function escapeHtml(value: string) {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

export function shouldRenderMarkdown(message: MessageEnvelope) {
  const role = String(message.role || '').toLowerCase()
  return !role.includes('user')
}

export function renderMessageMarkdown(message: MessageEnvelope, options: MarkdownFileContext = {}) {
  const raw = messageText(message)
  if (!raw) return ''
  try {
    return renderConversationMarkdown(raw, options)
  } catch {
    return `<pre>${escapeHtml(raw)}</pre>`
  }
}
