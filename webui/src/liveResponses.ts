import type { LiveActivityBlock, MessageEnvelope } from './api'

export type LiveResponse = {
  id: string
  input_message_ids: string[]
  input_trace_id: string
  text: string
  thinking_text: string
  activity_blocks: LiveActivityBlock[]
  is_streaming: boolean
}

export type LiveResponseState = {
  committed_message_id?: string
  response_id?: string
  response_input_message_ids?: string[]
  response_input_trace_id?: string
  completed_responses?: LiveResponse[]
}

// Response metadata is carried in full snapshots. Deltas belong to that same
// response; a boundary or an earlier tool's update always requires a snapshot.
export function readLiveResponseState(payload: LiveResponseState): LiveResponseState {
  return {
    committed_message_id: payload.committed_message_id,
    response_id: payload.response_id,
    response_input_message_ids: payload.response_input_message_ids,
    response_input_trace_id: payload.response_input_trace_id,
    completed_responses: payload.completed_responses,
  }
}

export function buildLiveResponses(
  state: LiveResponseState | undefined,
  text: string,
  thinkingText: string,
  activityBlocks: LiveActivityBlock[],
): LiveResponse[] {
  const responses = [...(state?.completed_responses || [])]
  responses.push({
    id: state?.response_id || 'live',
    input_message_ids: state?.response_input_message_ids || [],
    input_trace_id: state?.response_input_trace_id || '',
    text, thinking_text: thinkingText, activity_blocks: activityBlocks, is_streaming: true,
  })
  return responses
}

export function responseOwner(response: LiveResponse, messages: MessageEnvelope[]): string | null {
  const lastId = response.input_message_ids[response.input_message_ids.length - 1]
  const owner = messages.find(message => message.role === 'user' && (
    (lastId && message.id === lastId)
    || (!lastId && response.input_trace_id && message.trace_id === response.input_trace_id)
  ))
  return owner?.id || null
}
