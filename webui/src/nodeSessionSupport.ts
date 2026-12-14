/** Node types backed by the shared, durable conversation-session store. */
export function supportsNodeSessions(typeId: string) {
  return typeId === 'agent_node' || typeId === 'codex_node' || typeId === 'acp_agent_node'
}
