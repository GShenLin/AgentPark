import type { MemoryTurnSummary, LatestTurnProgressSummary, MessageEnvelope } from '../apiTypes'
import { isToolImageMessage, messageKey, normalizeMemoryRole, toolGroupParts, type FeedMessageEntry, type FeedProgressGroupEntry, type FeedTurnEntry } from './memoryFeedTools'

export type TurnProgressBlock = FeedProgressGroupEntry & {
  sealed: boolean
  completed: boolean
  processing: boolean
  lazyLoad: boolean
  summary: LatestTurnProgressSummary | null
}

export type TurnContentBlock = FeedMessageEntry | TurnProgressBlock

function isPinnedTurnMessage(message: MessageEnvelope) {
  return normalizeMemoryRole(message.role || '') === 'system' || isToolImageMessage(message)
}

/** Fold intermediate dialogue only after its final assistant record is persisted. */
export function memoryTurnSegments(
  entry: FeedTurnEntry,
  summary: MemoryTurnSummary | undefined,
  detailsLoaded: boolean,
): TurnContentBlock[] {
  const blocks: TurnContentBlock[] = []
  let pending: TurnContentBlock[] = []

  for (const block of assistantSegments(entry, summary, detailsLoaded)) {
    if (block.type === 'message' && normalizeMemoryRole(block.message.role || '') === 'assistant') {
      const messages: MessageEnvelope[] = []
      let itemCount = 0
      let toolCount = 0
      let lazyLoad = false
      for (const part of pending) {
        if (part.type === 'progress_group') {
          messages.push(...part.messages)
          itemCount += part.lazyLoad ? part.summary!.item_count : part.messages.length
          toolCount += part.lazyLoad ? part.summary!.tool_count : toolGroupParts(part).length
          lazyLoad ||= part.lazyLoad
        } else if (!isPinnedTurnMessage(part.message)) {
          messages.push(part.message)
          itemCount += 1
        }
      }
      const firstProcess = pending.find(part => part.type === 'progress_group' || !isPinnedTurnMessage(part.message))
      let completed: TurnProgressBlock | undefined
      if (itemCount) {
        completed = {
          type: 'progress_group', key: `${entry.key}-processing-before-${block.key}`,
          messages, startIndex: firstProcess!.type === 'progress_group' ? firstProcess!.startIndex : firstProcess!.index,
          sealed: true, completed: true, processing: false, lazyLoad,
          summary: { item_count: itemCount, tool_count: toolCount },
        }
      }
      for (const part of pending) {
        if (part.type === 'message' && isPinnedTurnMessage(part.message)) blocks.push(part)
        else if (completed) { blocks.push(completed); completed = undefined }
      }
      blocks.push(block)
      pending = []
    } else {
      pending.push(block)
    }
  }
  // No persisted final answer: keep the existing live presentation unchanged.
  return [...blocks, ...pending]
}

/** Use persisted message order, not timestamps (several records can share one). */
function assistantSegments(
  entry: FeedTurnEntry,
  summary: MemoryTurnSummary | undefined,
  detailsLoaded: boolean,
): TurnContentBlock[] {
  const blocks: TurnContentBlock[] = []
  const summaries = new Map(summary?.progress_segments.map(segment => [segment.after_message_id, segment]))
  let afterId: string | null = null
  let anchor = 'start'
  let messages: MessageEnvelope[] = []
  let startIndex = entry.startIndex + 1

  function flush(sealed: boolean) {
    const segmentSummary = summaries.get(afterId) ?? null
    const lazyLoad = !detailsLoaded && !!segmentSummary?.item_count
    const processing = !sealed && !!summary?.running
    if (messages.length || lazyLoad || processing) {
      blocks.push({
        type: 'progress_group',
        key: `${entry.key}-progress-${anchor}`,
        messages,
        startIndex,
        sealed,
        completed: false,
        processing,
        lazyLoad,
        summary: segmentSummary,
      })
    }
    messages = []
  }

  entry.bodyMessages.forEach((message, offset) => {
    const role = normalizeMemoryRole(message.role || '')
    const index = entry.startIndex + 1 + offset
    if (role === 'assistant' || role === 'progress') {
      flush(true)
      blocks.push({ type: 'message', key: messageKey(message, index), message, index })
      afterId = message.id ?? null
      anchor = `after-${messageKey(message, index)}`
      startIndex = index + 1
    } else if (role === 'system') {
      blocks.push({ type: 'message', key: messageKey(message, index), message, index })
    } else if (role !== 'metadata' && message.role !== 'voice') {
      messages.push(message)
    }
  })
  flush(false)
  return blocks
}
