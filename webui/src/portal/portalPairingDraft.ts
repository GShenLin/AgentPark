import { isDeviceCode } from '../peerNetworkApi'

// Keep completed codes on this directory entry across reloads and back navigation.
const key = 'agentparkPairingDraft'

function completeCode(value: unknown): string {
  return typeof value === 'string' && isDeviceCode(value) ? value : ''
}

export function readPairingDraft() {
  const draft = globalThis.history?.state?.[key]
  const first = completeCode(draft?.first)
  const second = completeCode(draft?.second)
  return first || second ? { first, second } : undefined
}

export function clearPairingDraft() {
  if (!globalThis.history?.state?.[key]) return
  const state = { ...history.state }
  delete state[key]
  history.replaceState(state, '')
}

export function savePairingDraft(first: string, second: string) {
  const draft = { first: completeCode(first), second: completeCode(second) }
  if (!draft.first && !draft.second) return clearPairingDraft()
  const previous = readPairingDraft()
  if (previous?.first === draft.first && previous.second === draft.second) return
  history.replaceState({ ...history.state, [key]: draft }, '')
}
