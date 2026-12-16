import { computed, ref } from 'vue'
import { type GatewayModel, type GatewayRequestProtocol, type GatewayProvider } from '../../gatewayApi'
import { t } from '../../i18n'

export const gatewayProtocolOptions: Array<{ id: GatewayRequestProtocol; labelKey: string }> = [
  { id: 'responses', labelKey: 'gateway.protocolResponses' },
  { id: 'chat_completions', labelKey: 'gateway.protocolChatCompletions' },
  { id: 'messages', labelKey: 'gateway.protocolMessages' },
  { id: 'images_generations', labelKey: 'gateway.protocolImageGeneration' },
  { id: 'images_edits', labelKey: 'gateway.protocolImageEditing' },
]

// The editor groups shared routing settings; the API stores one route per Provider and model ID.
type ProviderSettings = Omit<GatewayModel, 'id'>
type ModelIdEntry = { key: number; value: string }
type ProviderGroup = { key: number; settings: ProviderSettings; modelIds: ModelIdEntry[] }

export function isRealtimeRoute(route: ProviderSettings) {
  return route.protocols.includes('realtime_calls')
}

export function useGatewayModelEditor(initialModels: GatewayModel[], providers: () => GatewayProvider[]) {
  let nextKey = 0
  const groups = ref<ProviderGroup[]>([])
  const savedModels = ref<GatewayModel[]>([])
  const savedDraft = ref('')

  function draftSnapshot() {
    return JSON.stringify(groups.value.map((group) => ({
      ...group.settings, modelIds: group.modelIds.map((entry) => entry.value),
    })))
  }

  function reset(models: GatewayModel[]) {
    savedModels.value = models.map((model) => ({ ...model, protocols: [...model.protocols] }))
    const grouped = new Map<string, ProviderGroup>()
    for (const { id, ...settings } of models) {
      const groupId = JSON.stringify([
        settings.providerId, settings.enabled, [...settings.protocols].sort(),
      ])
      let group = grouped.get(groupId)
      if (!group) {
        group = { key: nextKey++, settings: { ...settings, protocols: [...settings.protocols] }, modelIds: [] }
        grouped.set(groupId, group)
      }
      group.modelIds.push({ key: nextKey++, value: id })
    }
    groups.value = [...grouped.values()]
    savedDraft.value = draftSnapshot()
  }
  reset(initialModels)

  const dirty = computed(() => draftSnapshot() !== savedDraft.value)
  const providerFor = (settings: ProviderSettings) => providers().find((provider) => provider.id === settings.providerId)
  const ordinaryProviders = computed(() => providers().filter(provider => provider.protocols.length > 0))
  const realtimeProviders = computed(() => providers().filter(provider => provider.realtimeModel))

  function realtimeChoices(group?: ProviderGroup) {
    return realtimeProviders.value.filter(provider => !groups.value.some(other => other.key !== group?.key
      && isRealtimeRoute(other.settings) && other.settings.providerId === provider.id))
  }

  const canAddRealtime = computed(() => realtimeChoices().length > 0
    && !groups.value.some(group => isRealtimeRoute(group.settings) && !group.settings.providerId))

  function addRealtimeGroup() {
    if (!canAddRealtime.value) return
    const choices = realtimeChoices()
    // When more than one account can serve the call, require an explicit choice.
    const provider = choices.length === 1 ? choices[0] : undefined
    groups.value.push({ key: nextKey++, settings: {
      providerId: provider?.id || '', protocols: ['realtime_calls'], enabled: true,
    }, modelIds: [{ key: nextKey++, value: provider?.realtimeModel || '' }] })
  }

  function changeSource(group: ProviderGroup) {
    if (isRealtimeRoute(group.settings)) {
      group.modelIds = [{ key: nextKey++, value: providerFor(group.settings)?.realtimeModel || '' }]
    } else {
      selectProvider(group.settings)
    }
  }

  function addGroup() {
    const provider = ordinaryProviders.value[0]
    groups.value.push({ key: nextKey++, settings: {
      providerId: provider?.id || '',
      protocols: [...(provider?.protocols || [])], enabled: true,
    }, modelIds: [{ key: nextKey++, value: '' }] })
  }

  function removeGroup(key: number) {
    groups.value = groups.value.filter((group) => group.key !== key)
  }

  function addModelId(group: ProviderGroup) {
    group.modelIds.push({ key: nextKey++, value: '' })
  }

  function removeModelId(group: ProviderGroup, key: number) {
    group.modelIds = group.modelIds.filter((entry) => entry.key !== key)
  }

  function selectProvider(settings: ProviderSettings) {
    settings.protocols = [...(providerFor(settings)?.protocols || [])]
  }

  function toggleProtocol(settings: ProviderSettings, protocol: GatewayRequestProtocol, checked: boolean) {
    settings.protocols = checked
      ? Array.from(new Set([...settings.protocols, protocol]))
      : settings.protocols.filter((item) => item !== protocol)
  }

  function discard() {
    reset(savedModels.value)
  }

  function prepareModels(): GatewayModel[] {
    const models: GatewayModel[] = []
    const ids = new Set<string>()
    for (const group of groups.value) {
      if (isRealtimeRoute(group.settings) && (
        group.settings.protocols.length !== 1 || group.modelIds.length !== 1 ||
        !group.settings.providerId || group.modelIds[0]!.value !== providerFor(group.settings)?.realtimeModel
      )) throw new Error(t('gateway.realtimeProviderRequired'))
      if (!group.modelIds.length || !group.settings.providerId || !group.settings.protocols.length) {
        throw new Error(t('gateway.invalidModelRow'))
      }
      for (const entry of group.modelIds) {
        const id = entry.value.trim()
        if (!/^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$/.test(id)) {
          throw new Error(t('gateway.invalidModelRow'))
        }
        const routeId = JSON.stringify([group.settings.providerId, id])
        if (ids.has(routeId)) {
          throw new Error(t('gateway.duplicateModelId', { id }))
        }
        ids.add(routeId)
        models.push({ ...group.settings, id, protocols: [...group.settings.protocols] })
      }
    }
    return models
  }

  return { groups, dirty, providerFor, addGroup, removeGroup, ordinaryProviders,
    realtimeProviders, realtimeChoices, canAddRealtime, addRealtimeGroup, changeSource,
    addModelId, removeModelId, selectProvider, toggleProtocol, discard, reset, prepareModels }
}

export type GatewayModelEditor = ReturnType<typeof useGatewayModelEditor>
