import { computed, ref, type Ref } from 'vue'
import { listGraphs, listNodeInstanceConfigs, type GraphInfo } from '../api'
import { appErrorMessage } from '../appErrorMessage'
import { copyNodeSession, listNodeSessions, type NodeSession } from '../nodeSessionsApi'
import { supportsNodeSessions } from '../nodeSessionSupport'
import type { AgentBoardContext } from './agent-board/context'
import { NEW_SIDE_CHAT_SESSION, readSelectionSendPreference } from './selectionSend'

export type SelectionAgentOption = { id: string; name: string; typeId: string }

export function useSelectionSendTargets(options: {
  open: Ref<boolean>
  sourceGraphId: () => string | undefined
  sourceNodeId: () => string | undefined
  board: AgentBoardContext | null
}) {
  const projects = ref<GraphInfo[]>([])
  const targetGraphId = ref('')
  const agents = ref<SelectionAgentOption[]>([])
  const targetNodeId = ref('')
  const sessions = ref<NodeSession[]>([])
  const selectedSessionId = ref(NEW_SIDE_CHAT_SESSION)
  const loadingAgents = ref(false)
  const branching = ref(false)
  const loadError = ref('')

  let projectsVersion = 0
  let agentsVersion = 0
  let sessionsVersion = 0
  let preferredGraphId = ''
  let preferredNodeId = ''

  const selectedAgent = computed(() => agents.value.find(item => item.id === targetNodeId.value) ?? null)
  const targetSupportsSessions = computed(() => !!selectedAgent.value && supportsNodeSessions(selectedAgent.value.typeId))
  const showProjectPicker = computed(() => projects.value.length > 1)
  const activeSessionId = computed(() =>
    targetSupportsSessions.value && selectedSessionId.value !== NEW_SIDE_CHAT_SESSION
      ? selectedSessionId.value
      : '',
  )

  function boardNodesForGraph(graphId: string): SelectionAgentOption[] {
    if (!options.board || (options.board.currentGraphId.value || '') !== graphId) return []
    return options.board.nodes.value.map(node => ({
      id: node.id,
      name: node.name || node.id,
      typeId: node.typeId,
    }))
  }

  function pickInitialAgentId(graphId: string, list: SelectionAgentOption[]): string {
    if (!list.length) return ''
    if (graphId === preferredGraphId && list.some(item => item.id === preferredNodeId)) {
      return preferredNodeId
    }
    const sourceNode = options.sourceNodeId()
    if (graphId === (options.sourceGraphId() || '') && sourceNode && list.some(item => item.id === sourceNode)) {
      return sourceNode
    }
    return list[0]!.id
  }

  async function loadSessionsForAgent(graphId: string, agent: SelectionAgentOption | null, resetSelection = true) {
    const version = ++sessionsVersion
    if (resetSelection) selectedSessionId.value = NEW_SIDE_CHAT_SESSION
    if (!graphId || !agent || !supportsNodeSessions(agent.typeId)) {
      sessions.value = []
      return
    }
    try {
      const result = await listNodeSessions({ graphId, nodeId: agent.id })
      if (version !== sessionsVersion || !options.open.value) return
      const active = result.sessions.filter(item => !item.archived)
      sessions.value = active
      if (selectedSessionId.value !== NEW_SIDE_CHAT_SESSION && !active.some(item => item.id === selectedSessionId.value)) {
        selectedSessionId.value = NEW_SIDE_CHAT_SESSION
      }
    } catch {
      if (version === sessionsVersion) sessions.value = []
    }
  }

  async function loadAgentsForGraph(graphId: string) {
    const version = ++agentsVersion
    loadError.value = ''
    if (!graphId) {
      agents.value = []
      targetNodeId.value = ''
      sessions.value = []
      selectedSessionId.value = NEW_SIDE_CHAT_SESSION
      loadingAgents.value = false
      return
    }
    const instant = boardNodesForGraph(graphId)
    if (instant.length) {
      agents.value = instant
      if (!instant.some(item => item.id === targetNodeId.value)) {
        targetNodeId.value = pickInitialAgentId(graphId, instant)
        void loadSessionsForAgent(graphId, instant.find(item => item.id === targetNodeId.value) ?? null, true)
      }
      loadingAgents.value = false
    } else {
      agents.value = []
      targetNodeId.value = ''
      sessions.value = []
      loadingAgents.value = true
    }
    try {
      const catalog = await listNodeInstanceConfigs(graphId, 0, 'board')
      if (version !== agentsVersion || !options.open.value) return
      const nextList: SelectionAgentOption[] = catalog.nodes.map(node => ({
        id: node.node_id,
        name: node.DisplayName || node.node_id,
        typeId: node.type_id,
      }))
      agents.value = nextList
      const previousId = targetNodeId.value
      const nextId = nextList.some(item => item.id === previousId)
        ? previousId
        : pickInitialAgentId(graphId, nextList)
      targetNodeId.value = nextId
      const chosen = nextList.find(item => item.id === nextId) ?? null
      void loadSessionsForAgent(graphId, chosen, nextId !== previousId)
    } catch (error) {
      if (version !== agentsVersion || !options.open.value) return
      if (!agents.value.length) loadError.value = appErrorMessage(error)
    } finally {
      if (version === agentsVersion) loadingAgents.value = false
    }
  }

  async function initialize() {
    const version = ++projectsVersion
    const preference = readSelectionSendPreference()
    preferredGraphId = preference.graphId || ''
    preferredNodeId = preference.nodeId || ''
    loadError.value = ''
    selectedSessionId.value = NEW_SIDE_CHAT_SESSION

    const fallbackGraphId = options.sourceGraphId() || options.board?.currentGraphId.value || 'default'
    const initialGraphId = preferredGraphId || fallbackGraphId
    projects.value = fallbackGraphId ? [{ id: fallbackGraphId, name: fallbackGraphId }] : []
    targetGraphId.value = initialGraphId
    void loadAgentsForGraph(initialGraphId)

    try {
      const loaded = await listGraphs()
      if (version !== projectsVersion || !options.open.value) return
      if (loaded.length) {
        projects.value = loaded
        const resolvedGraphId = loaded.some(item => item.id === preferredGraphId)
          ? preferredGraphId
          : loaded.some(item => item.id === fallbackGraphId)
            ? fallbackGraphId
            : loaded[0]!.id
        if (resolvedGraphId !== targetGraphId.value) {
          targetGraphId.value = resolvedGraphId
          void loadAgentsForGraph(resolvedGraphId)
        }
      }
    } catch (error) {
      if (version !== projectsVersion || !options.open.value) return
      if (!agents.value.length) loadError.value = appErrorMessage(error)
    }
  }

  function selectProject(nextGraphId: string) {
    targetGraphId.value = nextGraphId
    void loadAgentsForGraph(nextGraphId)
  }

  function selectAgent(nextNodeId: string) {
    targetNodeId.value = nextNodeId
    const chosen = agents.value.find(item => item.id === nextNodeId) ?? null
    void loadSessionsForAgent(targetGraphId.value, chosen, true)
  }

  function startNewSession() {
    selectedSessionId.value = NEW_SIDE_CHAT_SESSION
  }

  function attachCreatedSession(created: NodeSession) {
    sessions.value = [created, ...sessions.value.filter(item => item.id !== created.id)]
    selectedSessionId.value = created.id
  }

  async function branchSession(messageId: string) {
    const trimmed = messageId.trim()
    const graphId = targetGraphId.value
    const nodeId = targetNodeId.value
    const sessionId = activeSessionId.value
    if (!trimmed || !graphId || !nodeId || !sessionId || branching.value) return false
    branching.value = true
    try {
      const created = await copyNodeSession({ graphId, nodeId }, sessionId, trimmed)
      if (!options.open.value || targetGraphId.value !== graphId || targetNodeId.value !== nodeId) return false
      attachCreatedSession(created)
      return true
    } finally {
      branching.value = false
    }
  }

  function cancelPending() {
    projectsVersion += 1
    agentsVersion += 1
    sessionsVersion += 1
  }

  return {
    projects,
    targetGraphId,
    agents,
    targetNodeId,
    sessions,
    selectedSessionId,
    activeSessionId,
    loadingAgents,
    branching,
    loadError,
    selectedAgent,
    targetSupportsSessions,
    showProjectPicker,
    initialize,
    selectProject,
    selectAgent,
    startNewSession,
    attachCreatedSession,
    branchSession,
    cancelPending,
  }
}
