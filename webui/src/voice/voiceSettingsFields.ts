import { t } from '../i18n'
import { getSchemaFieldOptions } from '../composables/nodeSchemaFields'
/** Shared by desktop, mobile, and creation forms; catalogs come from the backend. */
type Option = { id: string; label: string }
type Model = Option & { voices: Option[] }
export type VoiceCatalog = { id: string; label: string; delegation: boolean; node_owned_dialogue: boolean; models: Model[] }
type Fields = Record<string, unknown>
type Schema = Record<string, any>

function catalogs(schema: Schema): Record<string, VoiceCatalog> {
  return schema.voice_provider_id?.catalogs || {}
}

function catalogFor(schema: Schema, provider: unknown) {
  const available = catalogs(schema)
  const key = String(provider || '')
  return Object.prototype.hasOwnProperty.call(available, key) ? available[key] : undefined
}

export function voiceFieldOptions(schema: Schema, fields: Fields, key: string, checkingSelected = false) {
  if (key === 'voice_provider_id') {
    const options = getSchemaFieldOptions(schema, key)
    const value = String(fields[key] || '')
    if (value && !options.some(option => option.value === value)) {
      options.push({ value, label: checkingSelected ? value : t('nodeUi.unavailableVoice', { value }) })
    }
    return options
  }
  if (key !== 'voice_model' && key !== 'voice') return undefined
  if (!fields.voice_provider_id) return [{ value: String(fields[key] || ''), label: t('nodeUi.chooseVoiceProvider') }]
  if (checkingSelected) {
    const value = String(fields[key] || '')
    return [{ value, label: value || t('nodeUi.loading') }]
  }
  const catalog = catalogFor(schema, fields.voice_provider_id)
  const model = catalog?.models.find(item => item.id === fields.voice_model)
  const values = (key === 'voice_model' ? catalog?.models : model?.voices) || []
  const options = values.map(item => ({ value: item.id, label: item.label }))
  const current = String(fields[key] || '')
  if (current && !values.some(item => item.id === current)) {
    options.unshift({ value: current, label: t('nodeUi.unavailableVoice', { value: current }) })
  } else if (!current) options.unshift({ value: '', label: t('nodeUi.chooseOption') })
  return options
}

export function voiceFieldChanges(schema: Schema, fields: Fields, key: string, value: unknown): Fields {
  if (key === 'voice_provider_id') {
    const model = catalogFor(schema, value)?.models[0]
    return { voice_provider_id: value, voice_model: model?.id || '', voice: model?.voices[0]?.id || '' }
  }
  if (key === 'voice_model') {
    const model = catalogFor(schema, fields.voice_provider_id)?.models.find(item => item.id === value)
    return { voice_model: value, voice: model?.voices[0]?.id || '' }
  }
  return { [key]: value }
}

export function voiceProviderHint(schema: Schema, fields: Fields, checking = false): string {
  const available = catalogs(schema)
  if (!Object.keys(available).length) return checking ? '' : t('nodeUi.noVoiceProviders')
  const provider = catalogFor(schema, fields.voice_provider_id)
  if (!provider) return ''
  if (provider.id === 'agentpark-realtime') return t('nodeUi.gatewayVoiceHint')
  return provider.delegation ? t('nodeUi.voiceDelegation') : t('nodeUi.voiceNoDelegation')
}
