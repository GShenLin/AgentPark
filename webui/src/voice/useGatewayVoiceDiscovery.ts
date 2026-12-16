import { computed, shallowReactive, watch } from 'vue'
import { getActiveApiBase, requestApiJson } from '../api'
import { appErrorMessage } from '../appErrorMessage'
import { t } from '../i18n'
import type { VoiceCatalog } from './voiceSettingsFields'

const MAX_CONCURRENT = 3

type VoiceFields = {
  schema: Record<string, any>
  fields: Record<string, unknown>
  resetKey: string
}

function record(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value)
}

function identifier(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0 && value.trim() === value
}

function validOptions(items: unknown): items is Array<Record<string, unknown>> {
  return Array.isArray(items) && items.length > 0
    && items.every(item => record(item) && identifier(item.id) && identifier(item.label))
    && new Set(items.map(item => item.id)).size === items.length
}

function gatewayCatalog(value: unknown): value is VoiceCatalog {
  return record(value) && value.id === 'agentpark-realtime' && identifier(value.label)
    && value.delegation === true && value.node_owned_dialogue === false
    && validOptions(value.models) && value.models.every(model => validOptions(model.voices))
}

export function parseGatewayVoiceResponse(value: unknown): VoiceCatalog | null {
  if (record(value) && (value.catalog === null || gatewayCatalog(value.catalog))) return value.catalog
  throw new Error(t('nodeUi.gatewayVoiceInvalidCatalog'))
}

/** Only the open disclosure owns these results. Its schema and persisted fields remain untouched. */
export function useGatewayVoiceDiscovery(props: VoiceFields, isOpen: () => boolean) {
  const discovered = shallowReactive(new Map<string, VoiceCatalog>())
  const pending = shallowReactive(new Set<string>())
  const failures = shallowReactive(new Map<string, string>())
  const candidates = computed<string[] | null>(previous => {
    const field = props.schema.voice_provider_id
    const raw: unknown = field?.gateway_candidates
    if (raw === undefined) return []
    if (!Array.isArray(raw) || !raw.every(identifier)) return null
    const ids = [...new Set(raw)].filter(id => !Object.prototype.hasOwnProperty.call(field.catalogs || {}, id))
    // Rendering an updated draft can rebuild an otherwise identical template.
    return previous && previous.length === ids.length && ids.every((id, i) => previous[i] === id) ? previous : ids
  })

  // A node switch also closes the disclosure. Only probe after that update has settled.
  watch([isOpen, candidates, () => props.resetKey], ([open, ids], _, onCleanup) => {
    discovered.clear()
    failures.clear()
    pending.clear()
    if (!open || !ids?.length) return
    const controller = new AbortController()
    const signal = controller.signal
    onCleanup(() => controller.abort())
    const base = getActiveApiBase()
    for (const id of ids) pending.add(id)
    const queue = ids.values()
    async function worker() {
      for (const id of queue) {
        if (signal.aborted) return
        try {
          const result: unknown = await requestApiJson(base, '/api/settings/providers/realtime-discovery', {
            method: 'POST', body: JSON.stringify({ provider_id: id }), signal,
          })
          if (signal.aborted) return
          const catalog = parseGatewayVoiceResponse(result)
          if (catalog) discovered.set(id, catalog)
        } catch (error) {
          if (!signal.aborted) failures.set(id, appErrorMessage(error))
        } finally {
          if (!signal.aborted) pending.delete(id)
        }
      }
    }
    for (let i = 0; i < Math.min(ids.length, MAX_CONCURRENT); i++) void worker()
  }, { flush: 'post' })

  const schema = computed(() => {
    if (!discovered.size) return props.schema
    const field = props.schema.voice_provider_id
    const matches = (candidates.value || []).filter(id => discovered.has(id))
    const catalogs = Object.fromEntries(matches.map(id => [id, discovered.get(id)]))
    const options = matches.map(id => ({ value: id, label: id }))
    return {
      ...props.schema,
      voice_provider_id: {
        ...field,
        catalogs: { ...field.catalogs, ...catalogs },
        options: [...(field.options || []), ...options],
      },
    }
  })

  const progress = computed(() => {
    if (!pending.size || !candidates.value) return ''
    const total = candidates.value.length
    return t('nodeUi.gatewayVoiceLoading', { done: total - pending.size, total })
  })
  const errors = computed(() => {
    if (!isOpen()) return []
    if (!candidates.value) return [t('nodeUi.gatewayVoiceInvalidCandidates')]
    return candidates.value.filter(id => failures.has(id))
      .map(provider => t('nodeUi.gatewayVoiceError', { provider, reason: failures.get(provider)! }))
  })
  const checkingSelected = computed(() => pending.has(String(props.fields.voice_provider_id || '')))
  return { schema, progress, errors, checkingSelected }
}
