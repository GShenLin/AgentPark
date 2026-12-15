import type { AcpField } from '../../harnessApi'
import { t } from '../../i18n'
import type { ProviderLimitDocument } from '../../settingsApi'
import { runProviderJob } from '../settings/providerTestJobs'

// Native ACP values use <quoted provider ID>/<verbatim model ID>. A model ID
// can contain slashes, and the option label is localized display text.
function parseModel(value: string) {
  if (value === 'unbound') return null
  const separator = value.indexOf('/')
  if (separator < 1 || separator === value.length - 1) throw new Error(t('acp.invalidModelId', { value }))
  return { provider: decodeURIComponent(value.slice(0, separator)), id: value.slice(separator + 1) }
}

export type ModelQueryFailure = { provider: string; reason: string }

type Observer = {
  disposed: () => boolean
  progress: (provider: string, waiting: boolean) => void
  reload: () => Promise<void>
  failures: (errors: ModelQueryFailure[]) => void
}

// The native chooser spans providers. Fetch the selected provider first so its
// results can be selected while the other chat providers are still responding.
export async function queryAcpModels(model: AcpField, observer: Observer) {
  const current = parseModel(String(model.current))?.provider
  const known = new Map<string, Set<string>>()
  for (const option of model.options ?? []) {
    const parsed = parseModel(option.value)
    if (!parsed) continue
    const ids = known.get(parsed.provider) ?? new Set<string>()
    ids.add(parsed.id)
    known.set(parsed.provider, ids)
  }
  if (!known.size) throw new Error(t('provider.noModels'))
  const others = [...known.keys()].filter(id => id !== current)
  const batches = current && known.has(current) ? [[current], others] : [others]
  const errors: ModelQueryFailure[] = []

  for (const ids of batches) {
    if (observer.disposed() || !ids.length) return
    observer.progress(ids.length === 1 ? ids[0]! : '', false)
    const result = await runProviderJob({ kind: 'model_refresh', providerIds: ids }, {
      disposed: observer.disposed,
      interval: 500,
      async progress(job, snapshot) {
        observer.progress(job.provider_id || (ids.length === 1 ? ids[0]! : ''), snapshot === null)
        if (!snapshot || ids.length === 1 || !job.index || snapshot.model_refresh_status !== 'running') return
        // Publish new candidates as soon as they arrive, without waiting for
        // slow providers or re-launching discovery for unchanged poll results.
        if (hasNewModels(snapshot, ids, known)) await observer.reload()
      },
    })
    if (!result || observer.disposed()) return
    let succeeded = false
    for (const provider of ids) {
      const discovery = result.providers[provider]?.model_discovery
      if (discovery?.supported) succeeded = true
      else errors.push({ provider, reason: discovery?.reason || t('provider.modelDiscoveryNoResult') })
    }
    observer.failures([...errors])
    if (succeeded) await observer.reload()
  }
}

function hasNewModels(snapshot: ProviderLimitDocument, ids: string[], known: Map<string, Set<string>>): boolean {
  const count = snapshot.model_refresh_completed_providers ?? 0
  if (!count) return false
  let changed = false
  for (const provider of ids) {
    const entry = snapshot.providers[provider]
    const models = known.get(provider)
    if (!models || !entry?.model_discovery?.supported) continue
    for (const model of entry.available_model_ids ?? []) {
      if (!models.has(model)) {
        models.add(model)
        changed = true
      }
    }
  }
  return changed
}
