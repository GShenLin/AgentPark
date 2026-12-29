import { onScopeDispose, ref } from 'vue'
import type { ProviderLimitDocument } from '../../settingsApi'
import { runProviderJob } from './providerTestJobs'
import { t } from '../../i18n'

type Provider = Record<string, unknown>

const DISCOVERABLE_PROVIDER_TYPES = new Set([
  'openai', 'deepseek', 'kimi', 'claude', 'doubao', 'grok', 'zhipu', 'gemini',
])

export function accountModelDiscoveryBinding(provider?: Provider | null): string | null {
  if (!provider) return null
  const type = String(provider.type || '').trim().toLowerCase()
  const mode = String(provider.authMode || 'api_key').trim().toLowerCase()
  const authProvider = String(provider.authProvider || type).trim().toLowerCase()
  const account = String(provider.authAccountId || '').trim()
  if (mode !== 'codex' && mode !== 'oauth' && !account) return null
  return JSON.stringify([type, mode, authProvider, account, mode === 'api_key' ? String(provider.baseUrl || '').trim() : ''])
}

export function providerModelDiscoveryKey(provider?: Provider | null): string | null {
  if (!provider) return null
  const binding = accountModelDiscoveryBinding(provider)
  if (binding) return binding
  const type = String(provider.type || '').trim().toLowerCase()
  if (!DISCOVERABLE_PROVIDER_TYPES.has(type)) return null
  const mode = String(provider.authMode || 'api_key').trim().toLowerCase()
  if (mode === 'none' || mode === 'vertex_adc') return null
  return JSON.stringify([
    'plain',
    type,
    mode,
    String(provider.baseUrl || '').trim(),
    String(provider.apiKey || '').trim(),
    String(provider.modelsUrl || '').trim(),
  ])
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

export function useAccountModelDiscovery(
  onComplete?: (ids: string[], result: ProviderLimitDocument) => void | Promise<void>,
) {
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
          const result = await runProviderJob({ kind: 'model_refresh', providerIds: batch }, {
            interval: 500, disposed: () => disposed,
          })
          if (!result) return
          limits.value = result
          for (const id of batch) {
            if (!result.providers[id]?.model_discovery) errors.value[id] = t('provider.modelDiscoveryNoResult')
          }
          await onComplete?.(batch, result)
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
