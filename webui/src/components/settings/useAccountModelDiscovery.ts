import { onScopeDispose, ref } from 'vue'
import { getProviderLimitTestJob, startProviderModelDiscovery, type ProviderLimitDocument } from '../../settingsApi'
import { t } from '../../i18n'

type Provider = Record<string, unknown>

export function accountModelDiscoveryBinding(provider?: Provider | null): string | null {
  if (!provider) return null
  const type = String(provider.type || '').trim().toLowerCase()
  const mode = String(provider.authMode || 'api_key').trim().toLowerCase()
  const authProvider = String(provider.authProvider || type).trim().toLowerCase()
  const account = String(provider.authAccountId || '').trim()
  if (mode !== 'codex' && mode !== 'oauth' && !account) return null
  return JSON.stringify([type, mode, authProvider, account, mode === 'api_key' ? String(provider.baseUrl || '').trim() : ''])
}

export function providersInDocument(data?: Record<string, unknown> | null): Record<string, Provider> {
  const providers = data?.providers
  return providers && typeof providers === 'object' && !Array.isArray(providers)
    ? providers as Record<string, Provider>
    : {}
}

export function changedAccountDiscoveryProviders(before: Record<string, unknown> | undefined, after: Record<string, unknown>): string[] {
  const previous = providersInDocument(before)
  return Object.entries(providersInDocument(after)).filter(([id, provider]) => {
    const binding = accountModelDiscoveryBinding(provider)
    return binding !== null && binding !== accountModelDiscoveryBinding(previous[id])
  }).map(([id]) => id)
}

export function useAccountModelDiscovery() {
  const limits = ref<ProviderLimitDocument | null>(null)
  const busyIds = ref<string[]>([])
  const errors = ref<Record<string, string>>({})
  const pending = new Set<string>()
  let running = false
  let disposed = false
  onScopeDispose(() => { disposed = true })

  async function refresh(ids: string[]) {
    if (disposed || !ids.length) return
    ids.forEach(id => pending.add(id))
    busyIds.value = [...new Set([...busyIds.value, ...ids])]
    if (running) return
    running = true
    try {
      while (!disposed && pending.size) {
        const batch = [...pending]
        pending.clear()
        for (const id of batch) delete errors.value[id]
        try {
          let reused: boolean
          do {
            let response = await startProviderModelDiscovery(30, batch)
            reused = response.job.reused === true
            while (!disposed && response.job.status === 'running') {
              await new Promise(resolve => setTimeout(resolve, 500))
              if (!disposed) response = await getProviderLimitTestJob(response.job.job_id)
            }
            if (disposed) return
            if (!reused) {
              if (response.job.status !== 'finished') {
                throw new Error(response.job.error || t('provider.modelDiscoveryFailed'))
              }
              limits.value = response.result
              for (const id of batch) {
                if (!response.result.providers[id]?.model_discovery) errors.value[id] = t('provider.modelDiscoveryNoResult')
              }
            }
          } while (reused)
        } catch (error) {
          const message = error instanceof Error ? error.message : String(error)
          for (const id of batch) errors.value[id] = message
        } finally {
          busyIds.value = busyIds.value.filter(id => !batch.includes(id) || pending.has(id))
        }
      }
    } finally {
      running = false
    }
  }

  return { limits, busyIds, errors, refresh }
}
