import { ref, type Ref } from 'vue'
import { listGraphs, setStartupGraphConfig, type GraphConfig, type GraphInfo } from '../../api'
import { useGlobalState } from '../../composables/useGlobalState'
import { t } from '../../i18n'
import { createEmptyProject, createProjectProvisioner } from '../../projectCreation'

export function useNewGraph(options: {
  graphNameInput?: Ref<string>
  graphWorkingPathInput?: Ref<string>
  graphs: Ref<GraphInfo[]>
  graphStatus: Ref<string | null>
}) {
  const creating = ref(false)
  const state = useGlobalState()
  const provisionProject = createProjectProvisioner()

  function rememberProject(summary: GraphInfo) {
    options.graphs.value = [...options.graphs.value.filter(project => project.id !== summary.id), summary]
  }

  async function createProjectForNode(name: string, folder: string) {
    const { graph, summary } = await createEmptyProject(name, folder)
    rememberProject(summary)
    return graph
  }

  async function createNewGraph(
    name = '', folder = '', existingId?: string,
  ): Promise<{ graph: GraphConfig; warning?: string } | null> {
    if (creating.value) return null
    creating.value = true
    options.graphStatus.value = null
    let created: GraphConfig | null = null
    try {
      const { graph, summary } = await provisionProject(name, folder, existingId)
      created = graph
      rememberProject(summary)
      const workingPath = folder.trim()
      state.selectedNodeId.value = null
      state.graphNodeFocusRequest.value = null
      state.currentGraphId.value = created.id
      state.currentGraphName.value = created.name
      state.currentGraphWorkingPath.value = workingPath
      if (options.graphNameInput) options.graphNameInput.value = created.name
      if (options.graphWorkingPathInput) options.graphWorkingPathInput.value = workingPath
      state.graphLoadRequest.value = created
      state.memoryMode.value = 'graph'
      state.memoryMeta.value = null
      await setStartupGraphConfig(created.id, created.name)
      options.graphs.value = await listGraphs()
      options.graphStatus.value = t('memory.graphCreated')
      return { graph: created }
    } catch (error: unknown) {
      const message = error instanceof Error ? error.message : String(error)
      options.graphStatus.value = message
      return created ? { graph: created, warning: message } : null
    } finally {
      creating.value = false
    }
  }

  return { creating, createNewGraph, createProjectForNode }
}
