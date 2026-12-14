export function projectConversationSelectionKey(graphId: string) {
  return `agentpark.project-conversation-node.v1:${graphId}`
}

export function readProjectConversationNode(graphId: string) {
  return window.localStorage.getItem(projectConversationSelectionKey(graphId))
}

export function saveProjectConversationNode(graphId: string, nodeId: string) {
  window.localStorage.setItem(projectConversationSelectionKey(graphId), nodeId)
}
