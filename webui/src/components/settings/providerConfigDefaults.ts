// Keep connection drafts local to the provider being edited, never in another type's config.
const connectionKeys = [
    'authMode', 'authProvider', 'authAccountId', 'apiKey', 'xApiKey', 'baseUrl',
    'vertexProject', 'vertexLocation', 'googleCredentialsPath',
    'speechAccessKeyId', 'speechSecretAccessKey', 'rtcAppId', 'responsesApi',
    'responsesWebSocket', 'responsesReplayReasoningItems', 'responsesItemLevelStreaming', 'fastMode', 'serviceTier',
]

export function createProviderTypeDrafts() {
  const connections = new Map<string, Record<string, unknown>>()
  function change(current: Record<string, unknown>, type: string) {
    const next = { ...current }
    const previous = String(current.type ?? '')
    if (type === previous) return next
    const connection: Record<string, unknown> = {}
    for (const key of connectionKeys) {
      if (key in next) connection[key] = next[key]
      delete next[key]
    }
    connections.set(previous, connection)
    if (type) next.type = type
    else delete next.type
    return Object.assign(next, connections.get(type))
  }
  return { change, clear: () => connections.clear() }
}

export function applyResponsesApiDefaults(provider: Record<string, unknown>) {
  if (typeof provider.responsesWebSocket !== 'boolean') {
    provider.responsesWebSocket = false
  }
  if (String(provider.type || '').trim().toLowerCase() === 'openai' && typeof provider.responsesReplayReasoningItems !== 'boolean') {
    provider.responsesReplayReasoningItems = false
  }
}
