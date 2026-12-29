import { computed, ref } from 'vue'
import type { MessageEnvelope } from '../../api'
import { useGlobalState } from '../../composables/useGlobalState'
import type { AgentBoardContext } from './context'

export function useNodeGoal(ctx: AgentBoardContext, nodeId: () => string | null) {
  const { lastError } = useGlobalState()
  const goalArmedByNode = ref<Record<string, boolean>>({})
  const selectedConfig = computed(() => {
    const id = nodeId()
    return id ? ctx.nodeConfigs.value[id] : undefined
  })
  const isAgentNode = computed(() => ctx.nodes.value.some(node => node.id === nodeId() && node.typeId === 'agent_node'))
  const selectedGoalState = computed(() => {
    const state = selectedConfig.value?.goal_state
    return state && typeof state === 'object' ? state as Record<string, unknown> : null
  })
  const selectedGoalText = computed(() => String(selectedConfig.value?.goal || '').trim())
  const hasPersistedGoal = computed(() => !!(selectedGoalText.value || selectedGoalState.value))
  const goalEnabled = computed(() => isAgentNode.value || hasPersistedGoal.value)
  const goalActive = computed(() => {
    const id = nodeId()
    return goalEnabled.value && (!!(id && goalArmedByNode.value[id]) || hasPersistedGoal.value)
  })
  const goalStatus = computed(() => {
    const explicit = String(selectedGoalState.value?.status || '').trim().toLowerCase()
    if (explicit) return explicit
    if (selectedGoalText.value) return 'active'
    if (goalActive.value) return 'armed'
    return ''
  })
  const goalTurnCount = computed<number | null>(() => {
    const raw = selectedGoalState.value?.turn_count
    if (typeof raw === 'number' && Number.isFinite(raw) && raw >= 0) return Math.floor(raw)
    if (typeof raw === 'string' && raw.trim() !== '') {
      const parsed = Number(raw.trim())
      if (Number.isFinite(parsed) && parsed >= 0) return Math.floor(parsed)
    }
    return null
  })
  const goalReason = computed(() => String(selectedGoalState.value?.reason || '').trim())
  const goalTitle = computed(() => {
    const status = String(selectedGoalState.value?.status || '').trim()
    const reason = goalReason.value
    if (selectedGoalText.value) {
      return reason ? `Goal ${status || 'set'}: ${reason}` : `Goal ${status || 'set'}`
    }
    if (!isAgentNode.value) return 'Goal mode is available on Agent nodes'
    return goalActive.value ? 'Disable goal mode' : 'Enable goal mode'
  })

  function payloadGoalText(payload: string | MessageEnvelope) {
    if (typeof payload === 'string') return payload.trim()
    const parts = Array.isArray(payload?.parts) ? payload.parts : []
    const texts: string[] = []
    for (const part of parts) {
      if (part.type === 'text') {
        const text = String(part.text || '').trim()
        if (text) texts.push(text)
      } else if (part.type === 'resource') {
        const resource = part.resource
        const uri = String(resource?.uri || '').trim()
        if (uri) texts.push(`[${String(resource?.kind || 'file')}] ${uri}`)
      } else if (part.type === 'structured') {
        texts.push(JSON.stringify(part.data))
      }
    }
    return texts.join('\n').trim()
  }

  async function persistGoalForSend(targetNodeId: string, payload: string | MessageEnvelope) {
    if (!goalActive.value || !isAgentNode.value) return
    const objective = payloadGoalText(payload)
    if (!objective) {
      throw new Error('Goal mode requires non-empty input.')
    }
    await ctx.setNodeFields(targetNodeId, {
      goal: objective,
      goal_state: {
        status: 'active',
        reason: 'Goal started from node input.',
        turn_count: 0,
        updated_at: new Date().toISOString(),
      },
    })
  }

  async function stopGoal() {
    const id = nodeId()
    if (!id || !goalActive.value) return
    lastError.value = null
    try {
      goalArmedByNode.value = { ...goalArmedByNode.value, [id]: false }
      if (hasPersistedGoal.value) {
        await ctx.clearNodeFields(id, ['goal', 'goal_state'])
      }
    } catch (error) {
      lastError.value = error instanceof Error ? error.message : String(error)
    }
  }

  async function toggleGoal() {
    const id = nodeId()
    if (!id || !goalEnabled.value) return
    if (goalActive.value) {
      await stopGoal()
      return
    }
    lastError.value = null
    goalArmedByNode.value = { ...goalArmedByNode.value, [id]: true }
  }

  return {
    goalActive,
    goalEnabled,
    goalTitle,
    goalText: selectedGoalText,
    goalStatus,
    goalTurnCount,
    goalReason,
    hasPersistedGoal,
    toggleGoal,
    stopGoal,
    persistGoalForSend,
  }
}
