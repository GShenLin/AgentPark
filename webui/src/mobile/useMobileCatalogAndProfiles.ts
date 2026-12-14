import type { ComputedRef, Ref } from 'vue'
import {
  listAgentProfiles,
  listNodes,
  listProviders,
  listTools,
  loadAgentProfileIntoNode,
  saveAgentProfileFromNode,
  setStartupGraphConfig,
  type AgentProfile,
  type MobileGraph,
  type MobileGraphInstance,
  type MobileNode,
  type MobilePc,
  type NodeInfo,
  type NodeInstanceConfig,
  type ProviderInfo,
} from '../api'
import { t } from '../i18n'
import { createProjectProvisioner } from '../projectCreation'
import { deleteProjectWithUndo } from '../projectDeletion'
import { loadMobileNodeEditorConfig } from './mobileNodeEditorConfig'
import type { MobileChatSelection, MobileRuntimeCursors } from './mobileOutputRoutes'

export function useMobileCatalogAndProfiles(options: {
  cursors: MobileRuntimeCursors
  selectedPc: Ref<MobilePc | null>
  selectedGraph: Ref<MobileGraph | null>
  selectedNode: Ref<MobileNode | null>
  flatGraphs: ComputedRef<MobileGraph[]>
  graphInstances: Ref<MobileGraphInstance[]>
  nodeConfigs: Ref<Record<string, NodeInstanceConfig>>
  availableNodeTypes: Ref<NodeInfo[]>
  agentProfiles: Ref<AgentProfile[]>
  providers: Ref<ProviderInfo[]>
  availableTools: Ref<string[]>
  requireChatSelection: () => MobileChatSelection
  refreshDirectory: () => Promise<void>
  selectGraph: (graph: MobileGraph) => Promise<void>
  backToGraphs: () => void
  logMobileGraphEvent: (event: string, payload?: Record<string, unknown>) => void
  setError: (value: unknown) => void
}) {
  const {
    cursors,
    selectedPc,
    selectedGraph,
    selectedNode,
    flatGraphs,
    graphInstances,
    nodeConfigs,
    availableNodeTypes,
    agentProfiles,
    providers,
    availableTools,
    requireChatSelection,
    refreshDirectory,
    selectGraph,
    backToGraphs,
    logMobileGraphEvent,
    setError,
  } = options

  const provisionProject = createProjectProvisioner()

  function mergeNodeConfig(nodeId: string, patch: Record<string, unknown>) {
    const safeNodeId = String(nodeId || '').trim()
    if (!safeNodeId) return
    const existing = nodeConfigs.value[safeNodeId]
    nodeConfigs.value = {
      ...nodeConfigs.value,
      [safeNodeId]: {
        ...(existing || ({ node_id: safeNodeId, type_id: '' } as NodeInstanceConfig)),
        ...(patch as Partial<NodeInstanceConfig>),
        node_id: safeNodeId,
      } as NodeInstanceConfig,
    }
  }

  async function refreshEditorCatalog() {
    const [nextProviders, nextTools, nextNodeTypes] = await Promise.all([listProviders(), listTools(), listNodes()])
    providers.value = nextProviders
    availableTools.value = nextTools
    availableNodeTypes.value = nextNodeTypes
  }

  async function loadEditorCatalog() {
    if (providers.value.length && availableTools.value.length && availableNodeTypes.value.length) return
    await refreshEditorCatalog()
  }

  async function refreshAgentProfiles() {
    agentProfiles.value = await listAgentProfiles()
  }

  async function refreshSelectedNodeConfig() {
    const graphId = String(selectedGraph.value?.id || '').trim()
    const nodeId = String(selectedNode.value?.id || '').trim()
    if (!graphId) throw new Error('Graph selection is required')
    if (!nodeId) throw new Error('Agent selection is required')
    const selected = await loadMobileNodeEditorConfig(nodeId, graphId)
    nodeConfigs.value = { ...nodeConfigs.value, [nodeId]: selected }
  }

  async function saveSelectedNodeProfile(profileId: string, profileName: string) {
    const { graphId, nodeId } = requireChatSelection()
    const safeProfileId = String(profileId || '').trim()
    if (!safeProfileId) throw new Error('Profile ID is required')
    const safeProfileName = String(profileName || '').trim() || safeProfileId
    setError('')
    try {
      const result = await saveAgentProfileFromNode({
        graph_id: graphId,
        node_id: nodeId,
        profile_id: safeProfileId,
        profile_name: safeProfileName,
      })
      await refreshAgentProfiles()
      window.dispatchEvent(new CustomEvent('agent-profiles-changed'))
      return result
    } catch (e) {
      setError(e)
      throw e
    }
  }

  async function loadSelectedNodeProfile(profileId: string) {
    const { graphId, nodeId } = requireChatSelection()
    const safeProfileId = String(profileId || '').trim()
    if (!safeProfileId) throw new Error('Profile ID is required')
    setError('')
    try {
      const result = await loadAgentProfileIntoNode(safeProfileId, { graph_id: graphId, node_id: nodeId })
      if (result.config?.after && typeof result.config.after === 'object') {
        mergeNodeConfig(nodeId, result.config.after)
      }
      logMobileGraphEvent('node_config_updated', {
        node_id: nodeId,
        node_instance_id: nodeId,
        profile_id: safeProfileId,
        changed_fields: result.config?.changed_fields || [],
        event_handlers: result.event_rules?.handlers || 0,
      })
      return result
    } catch (e) {
      setError(e)
      throw e
    }
  }

  async function createProject(name: string, folder: string) {
    const pcId = selectedPc.value?.id
    if (!pcId) throw new Error('PC selection is required')
    const generation = cursors.connectionGeneration
    const { graph } = await provisionProject(name, folder)
    if (generation !== cursors.connectionGeneration || selectedPc.value?.id !== pcId) return
    const [startup, directory] = await Promise.allSettled([
      setStartupGraphConfig(graph.id, graph.name),
      refreshDirectory(),
    ])
    if (generation !== cursors.connectionGeneration || selectedPc.value?.id !== pcId) return
    if (directory.status === 'rejected') {
      setError(directory.reason)
      return
    }
    const created = flatGraphs.value.find(item => item.id === graph.id)
    if (created) await selectGraph(created)
    else setError(t('nodeUi.locationMissingGraphId', { id: graph.id }))
    if (startup.status === 'rejected') setError(startup.reason)
  }

  async function deleteProject(project: MobileGraph) {
    const generation = cursors.connectionGeneration
    const pcId = selectedPc.value?.id
    await deleteProjectWithUndo(project)
    if (generation !== cursors.connectionGeneration || selectedPc.value?.id !== pcId) return
    graphInstances.value = graphInstances.value.map(instance => ({
      ...instance,
      graphs: instance.graphs.filter(graph => graph.id !== project.id),
    }))
    if (selectedGraph.value?.id === project.id) backToGraphs()
  }

  function updateProjectSummary(projectId: string, changes: Partial<Pick<MobileGraph, 'name' | 'private'>>) {
    graphInstances.value = graphInstances.value.map(instance => ({
      ...instance,
      graphs: instance.graphs.map(graph => graph.id === projectId ? { ...graph, ...changes } : graph),
    }))
    if (selectedGraph.value?.id === projectId) {
      const updated = flatGraphs.value.find(graph => graph.id === projectId)
      if (updated) selectedGraph.value = updated
    }
  }

  return {
    loadEditorCatalog,
    refreshEditorCatalog,
    refreshAgentProfiles,
    refreshSelectedNodeConfig,
    saveSelectedNodeProfile,
    loadSelectedNodeProfile,
    createProject,
    deleteProject,
    updateProjectSummary,
    mergeNodeConfig,
  }
}
