import { onScopeDispose, ref } from 'vue'
import { listProviders, type ProviderInfo } from '../../api'
import type { NodeSchemaOption } from '../../composables/nodeSchemaFields'
import { providerModelIds } from '../../composables/useAgentNodeCreateSchema'
import { t } from '../../i18n'
import { runProviderJob } from '../settings/providerTestJobs'

export function useProviderModelRefresh() {
  const busyProviderId = ref('')
  const errorMessage = ref('')
  const refreshedOptions = ref<Record<string, NodeSchemaOption[]>>({})
  let disposed = false

  onScopeDispose(() => {
    disposed = true
  })

  function clearError() {
    errorMessage.value = ''
  }

  function clearProviderCache(providerId: string) {
    if (!providerId || !refreshedOptions.value[providerId]) return
    const next = { ...refreshedOptions.value }
    delete next[providerId]
    refreshedOptions.value = next
  }

  async function refresh(providerId: string): Promise<ProviderInfo[] | null> {
    const id = String(providerId || '').trim()
    if (!id || busyProviderId.value) return null
    busyProviderId.value = id
    errorMessage.value = ''
    try {
      const result = await runProviderJob({ kind: 'model_refresh', providerIds: [id] }, {
        interval: 500,
        disposed: () => disposed,
      })
      if (!result || disposed) return null
      const entry = result.providers?.[id]
      const discovery = entry?.model_discovery
      if (discovery && !discovery.supported) {
        errorMessage.value = discovery.reason || t('provider.modelDiscoveryFailed')
      } else if (!discovery) {
        errorMessage.value = t('provider.modelDiscoveryNoResult')
      }
      const nextProviders = await listProviders()
      if (disposed) return null
      const updated = nextProviders.find(item => String(item.id || '').trim() === id)
      const modelIds = providerModelIds(updated)
      if (modelIds.length) {
        refreshedOptions.value = {
          ...refreshedOptions.value,
          [id]: modelIds.map(value => ({ value, label: value })),
        }
      }
      return nextProviders
    } catch (error) {
      if (!disposed) {
        errorMessage.value = error instanceof Error ? error.message : String(error)
      }
      return null
    } finally {
      if (busyProviderId.value === id) busyProviderId.value = ''
    }
  }

  return {
    busyProviderId,
    errorMessage,
    refreshedOptions,
    clearError,
    clearProviderCache,
    refresh,
  }
}
