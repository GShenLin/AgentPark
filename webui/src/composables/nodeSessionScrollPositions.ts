import type { VirtualItem } from '@tanstack/vue-virtual'
import { reactive } from 'vue'
import { getActiveApiBase } from '../api'
import type { SessionTarget } from '../nodeSessionsApi'

export type SessionScrollPosition = {
  top?: number
  atBottom?: boolean
  measurements?: VirtualItem[]
}

// Reading positions belong to the open workspace, not a mounted agent panel.
// Include the service so identical graph/node/session IDs on different PCs stay separate.
const positions = new Map<string, SessionScrollPosition>()
const keyFor = (target: SessionTarget, sessionId: string, base: string) =>
  JSON.stringify([base, target.graphId, target.nodeId, sessionId])

export function getNodeSessionScrollPosition(target: SessionTarget, sessionId: string, base = getActiveApiBase()) {
  const key = keyFor(target, sessionId, base)
  let position = positions.get(key)
  if (!position) {
    position = reactive<SessionScrollPosition>({})
    positions.set(key, position)
  }
  return position
}

export function forgetNodeSessionScrollPosition(target: SessionTarget, sessionId: string, base = getActiveApiBase()) {
  positions.delete(keyFor(target, sessionId, base))
}
