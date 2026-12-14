import { computed, inject, ref, type InjectionKey, type Ref } from 'vue'
import { createNodeFromAgentProfile, type AgentProfile, type AgentProfileEditorPayload } from '../../api'
import { createUniqueNodeId } from '../../nodeId'
import { t } from '../../i18n'

export const presetProjectKey: InjectionKey<{
  graphId: Readonly<Ref<string | null>>
  nodeIds: () => string[]
  refreshNodes: () => Promise<void>
}> = Symbol('preset-project')

export function usePresetAgentCreation() {
  const project = inject(presetProjectKey, null)
  const canCreateAgent = computed(() => !!project?.graphId.value)
  const creatingAgent = ref(false)

  async function createAgent(
    profile: AgentProfile,
    draft: AgentProfileEditorPayload | undefined,
    reportCreated: (message: string) => void,
  ) {
    const graphId = project?.graphId.value
    if (!project || !graphId) throw new Error(t('settingsDetail.selectProjectForPreset'))
    if (creatingAgent.value) return
    const preset = draft?.node_preset ?? profile
    const nodeId = createUniqueNodeId(preset.node_name || preset.name, project.nodeIds())
    creatingAgent.value = true
    try {
      const created = await createNodeFromAgentProfile(profile.id, {
        graph_id: graphId, node_id: nodeId, name: nodeId,
      }, draft)
      reportCreated(t('settingsDetail.presetCreatedAgent', { project: graphId, agent: created.node_id }))
      if (project.graphId.value === graphId) await project.refreshNodes()
    } finally {
      creatingAgent.value = false
    }
  }
  return { canCreateAgent, creatingAgent, createAgent }
}
