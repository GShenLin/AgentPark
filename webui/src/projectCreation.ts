import {
  createNodeFromAgentProfile, listAgentProfiles, listNodeInstanceConfigs, loadGraph, saveGraph,
  updateNodeInstanceConfig, type GraphConfig,
} from './api'
import { t } from './i18n'
import { createBrowserUuid } from './utils/browserId'

type StarterDraft = { id: string; existingId?: string; nodeStarted: boolean; nodeFolder?: string }

function emptyProject(id: string, name: string, workingPath: string): GraphConfig {
  return { id, name: name.trim() || id, working_path: workingPath, nodes: [], output_routes: {} }
}

async function saveProject(graph: GraphConfig, saveReason: string) {
  const summary = await saveGraph(graph.id, graph, { saveReason, ...(saveReason === 'project_attach_folder' ? { preserveName: true } : {}) })
  return { graph: { ...graph, id: summary.id, name: summary.name }, summary }
}

export function createEmptyProject(name: string, folder: string) {
  return saveProject(emptyProject('graph-' + createBrowserUuid(), name, folder.trim()), 'new_empty_graph')
}

async function prepareProjectAgent(pending: StarterDraft, workingPath: string) {
  if (pending.nodeFolder === workingPath) return
  const profiles = await listAgentProfiles()
  const profile = profiles.find(entry => entry.id === 'Agent' && entry.node_type_id === 'agent_node')
  if (!profile) throw new Error(t('workspace.starterPresetMissing'))
  if (pending.existingId && !pending.nodeStarted) {
    const { nodes } = await listNodeInstanceConfigs(pending.id)
    if (nodes.length > 0) throw new Error(t('workspace.projectAlreadyHasNodes'))
  }
  const nodeId = 'Agent'
  if (!pending.nodeStarted) {
    // Starter projects copy tools from the Agent preset and use its local model.
    await createNodeFromAgentProfile(profile.id, {
      node_id: nodeId, graph_id: pending.id, name: nodeId, project_starter: true,
    })
    pending.nodeStarted = true
  }
  const result = await updateNodeInstanceConfig(nodeId, {
    fields: { working_path: workingPath, remote_enabled: false, remote_worker_id: '' },
  }, pending.id)
  if (result.after.working_path !== workingPath) throw new Error(t('personal.saveUnconfirmed'))
  pending.nodeFolder = workingPath
}

export function createProjectProvisioner() {
  let starterDraft: StarterDraft | undefined

  return async function provisionProject(name: string, folder: string, existingId?: string) {
    const workingPath = folder.trim()
    if (!workingPath) {
      if (existingId) throw new Error(t('workspace.noFolderSelected'))
      return createEmptyProject(name, '')
    }
    if (!starterDraft || starterDraft.existingId !== existingId) {
      starterDraft = { id: existingId || 'graph-' + createBrowserUuid(), existingId, nodeStarted: false }
    }
    const draft = starterDraft
    const graph: GraphConfig = existingId
      ? { ...await loadGraph(existingId), working_path: workingPath }
      : emptyProject(draft.id, name, workingPath)
    // Prepare the starter agent before publishing the project in the directory.
    await prepareProjectAgent(draft, workingPath)
    const saved = await saveProject(graph, existingId ? 'project_attach_folder' : 'new_project_with_agent')
    starterDraft = undefined
    return saved
  }
}
