import type { LiveActivityBlock, LoadMemoryTurnDetails, MessageEnvelope } from '../api'
import type { LiveResponseState } from '../liveResponses'

export interface ConversationFeedContent {
  messages: MessageEnvelope[]
  markdownPreview: boolean
  loadTurnDetails: LoadMemoryTurnDetails
  liveMessage?: string
  thinkingMessage?: string
  activityMessage?: string
  activityBlocks?: LiveActivityBlock[]
  responseState?: LiveResponseState
  nodeId?: string
  graphId?: string
  wordWrap?: boolean
  compact?: boolean
  canBranch?: boolean
  branchDisabled?: boolean
  branchTitle?: string
}
