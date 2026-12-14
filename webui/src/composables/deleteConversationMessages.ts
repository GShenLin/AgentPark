import { deleteNodeInstanceMemoryMessage, deleteNodeInstanceMemoryMessages, deleteNodeInstanceMemoryTurn, type MessageEnvelope } from '../api'
import { t } from '../i18n'
import { deleteSessionHistory, type SessionTarget } from '../nodeSessionsApi'
import { recordDeletionUndo } from './useDeletionUndo'

export type ConversationDeletion = MessageEnvelope | MessageEnvelope[] | { kind: 'turn'; userMessage: MessageEnvelope }

export async function deleteConversationMessages({ graphId, nodeId }: SessionTarget, target: ConversationDeletion, sessionId?: string) {
  if (!nodeId) return []
  if ('userMessage' in target) {
    const userMessageId = String(target.userMessage.id || '').trim()
    if (!userMessageId || !window.confirm(t('mobile.deleteTurnConfirm'))) return []
    const result = sessionId !== undefined
      ? await deleteSessionHistory({ graphId, nodeId }, sessionId, { kind: 'turn', user_message_id: userMessageId })
      : await deleteNodeInstanceMemoryTurn(nodeId, userMessageId, graphId)
    if (result.undo_token) {
      recordDeletionUndo({ token: result.undo_token, kind: 'delete_dialogue', label: t('mobile.conversationTurn') })
    }
    return result.message_ids
  }

  const messages = Array.isArray(target) ? target : [target]
  const ids = [...new Set(messages.map(message => String(message.id || '').trim()).filter(Boolean))]
  if (!ids.length) return []
  const label = ids.length === 1 ? t('mobile.conversationEntry') : t('mobile.conversationEntries', { count: ids.length })
  if (!window.confirm(t('mobile.deleteEntryConfirm', { label }))) return []
  const result = sessionId !== undefined
    ? await deleteSessionHistory({ graphId, nodeId }, sessionId, { kind: 'messages', message_ids: ids })
    : ids.length === 1
    ? await deleteNodeInstanceMemoryMessage(nodeId, ids[0]!, graphId)
    : await deleteNodeInstanceMemoryMessages(nodeId, ids, graphId)
  if (result.undo_token) recordDeletionUndo({ token: result.undo_token, kind: 'delete_dialogue', label })
  return 'message_ids' in result ? result.message_ids : ids
}
