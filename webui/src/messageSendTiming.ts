import { createBrowserUuid } from './utils/browserId'

export type MessageSendTiming = {
  traceId: string
  mark: (stage: 'request' | 'acknowledged' | 'failed') => void
}

// User Timing entries stay in this tab and contain IDs only, never draft text.
export function beginMessageSend(): MessageSendTiming {
  const traceId = createBrowserUuid()
  const prefix = `agentpark:send:${traceId}`
  performance.mark(`${prefix}:intent`)
  return { traceId, mark: stage => { performance.mark(`${prefix}:${stage}`) } }
}
