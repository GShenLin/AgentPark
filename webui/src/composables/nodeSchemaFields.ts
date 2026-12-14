import { schemaText, providerFeatureHint, type SchemaMessage, readSchemaMessage } from '../i18n/nodeSchema'
export type NodeSchemaField = Record<string, any>
export type NodeSchema = Record<string, NodeSchemaField>

export type NodeSchemaOption = {
  value: string
  label: string
  kind?: string
  description?: string
  source?: string
  enabled?: boolean
  default_availability?: 'chat' | 'chat_with_memory'
  status?: string
  diagnostics?: string[]
  dependencies?: Array<{ kind: string; id: string }>
  config_schema?: Record<string, unknown>
  effective?: string
}

function normalizeSchemaField(field: unknown): NodeSchemaField {
  return field && typeof field === 'object' && !Array.isArray(field) ? (field as NodeSchemaField) : {}
}

export function getSchemaField(schema: NodeSchema | null | undefined, key: string): NodeSchemaField {
  return normalizeSchemaField(schema?.[key])
}

export function getSchemaFieldType(schema: NodeSchema | null | undefined, key: string): string {
  const type = getSchemaField(schema, key).type
  return String(type || 'text')
}

export function getSchemaFieldLabel(schema: NodeSchema | null | undefined, key: string): string {
  const label = getSchemaField(schema, key).label
  return schemaText(String(label || key), 'label', readSchemaMessage(getSchemaField(schema, key).label_i18n))
}

export function getSchemaFieldHint(schema: NodeSchema | null | undefined, key: string): string {
  const field = getSchemaField(schema, key)
  if (field.provider_feature) return providerFeatureHint(getSchemaFieldLabel(schema, key), field.provider_feature)
  const hint = field.description ?? field.hint
  return schemaText(String(hint || '').trim(), 'description', readSchemaMessage(field.description_i18n))
}

export function getSchemaFieldText(schema: NodeSchema | null | undefined, key: string, value: unknown): string {
  if (getSchemaFieldType(schema, key) === 'json' && value != null && typeof value === 'object') {
    try {
      return JSON.stringify(value, null, 2)
    } catch {
      return String(value)
    }
  }
  return String(value ?? '')
}

export function getSchemaInputType(schema: NodeSchema | null | undefined, key: string): string {
  return getSchemaFieldType(schema, key) === 'number' ? 'number' : 'text'
}

export function isSchemaBooleanValue(value: unknown): boolean {
  if (typeof value === 'boolean') return value
  const text = String(value ?? '').trim().toLowerCase()
  return ['true', '1', 'yes', 'on', 'enabled'].includes(text)
}

export function isSchemaSelectField(schema: NodeSchema | null | undefined, key: string): boolean {
  const field = getSchemaField(schema, key)
  if (String(field.type || '').trim().toLowerCase() === 'select') return true
  return Array.isArray(field.options) && field.options.length > 0
}

export function isSchemaMultiSelectField(schema: NodeSchema | null | undefined, key: string): boolean {
  const field = getSchemaField(schema, key)
  return String(field.type || '').trim().toLowerCase() === 'multiselect'
}

export function getSchemaFieldOptions(schema: NodeSchema | null | undefined, key: string): NodeSchemaOption[] {
  const field = getSchemaField(schema, key)
  const rawOptions = Array.isArray(field.options) ? field.options : []
  // Catalog entities are names chosen by users/providers, not enum UI labels.
  const namedEntities = ['provider_id', 'model', 'voice_provider_id', 'voice_model', 'voice', 'audio_model', 'audio_speaker', 'tts_model', 'tts_speaker', 'realtime_speaker', 'simultrans_speaker', 'tools', 'skills', 'mcp_servers', 'plugins', 'knowledge_ids']
  const optionLabel = (label: string, message?: SchemaMessage) => message || !namedEntities.includes(key) || (key === 'voice_provider_id' && label === '请选择语音 Provider')
    ? schemaText(label, 'option', message) : label
  return rawOptions
    .map((option) => {
      if (option && typeof option === 'object' && !Array.isArray(option)) {
        const raw = option as Record<string, unknown>
        const value = raw.value
        const label = raw.label
        const normalized: NodeSchemaOption = {
          value: String(value ?? ''),
          label: optionLabel(String(label ?? value ?? ''), readSchemaMessage(raw.label_i18n)),
        }
        const kind = String(raw.kind ?? '').trim()
        if (kind) normalized.kind = kind
        const description = String(raw.description ?? '').trim()
        if (description) normalized.description = description
        const source = String(raw.source ?? '').trim()
        if (source) normalized.source = source
        if (typeof raw.enabled === 'boolean') normalized.enabled = raw.enabled
        if (raw.default_availability === 'chat' || raw.default_availability === 'chat_with_memory') {
          normalized.default_availability = raw.default_availability
        }
        const status = String(raw.status ?? '').trim()
        if (status) normalized.status = status
        if (Array.isArray(raw.diagnostics)) {
          normalized.diagnostics = raw.diagnostics.map((item) => String(item || '').trim()).filter(Boolean)
        }
        if (Array.isArray(raw.dependencies)) {
          normalized.dependencies = raw.dependencies
            .map((item) => {
              if (!item || typeof item !== 'object' || Array.isArray(item)) return null
              const dep = item as Record<string, unknown>
              const depKind = String(dep.kind ?? '').trim()
              const depId = String(dep.id ?? '').trim()
              return depKind && depId ? { kind: depKind, id: depId } : null
            })
            .filter((item): item is { kind: string; id: string } => item != null)
        }
        if (raw.config_schema && typeof raw.config_schema === 'object' && !Array.isArray(raw.config_schema)) {
          normalized.config_schema = raw.config_schema as Record<string, unknown>
        }
        const effective = String(raw.effective ?? '').trim()
        if (effective) normalized.effective = effective
        return normalized
      }
      return {
        value: String(option ?? ''),
        label: optionLabel(String(option ?? '')),
      }
    })
    .filter((option) => option.label !== '')
}

export function getSchemaInputAttrs(schema: NodeSchema | null | undefined, key: string): Record<string, string | number> {
  const field = getSchemaField(schema, key)
  const attrs: Record<string, string | number> = {}
  const placeholder = String(field.placeholder || '').trim()
  if (placeholder) attrs.placeholder = schemaText(placeholder, 'description', readSchemaMessage(field.placeholder_i18n))
  for (const attrKey of ['min', 'max', 'step'] as const) {
    const value = field[attrKey]
    if (typeof value === 'number' && Number.isFinite(value)) {
      attrs[attrKey] = value
    } else if (typeof value === 'string' && value.trim()) {
      attrs[attrKey] = value.trim()
    }
  }
  return attrs
}

function getSchemaValueType(schema: NodeSchema | null | undefined, key: string): string {
  const field = getSchemaField(schema, key)
  const explicit = String(field.value_type || field.valueType || '').trim().toLowerCase()
  if (explicit) return explicit
  const type = getSchemaFieldType(schema, key)
  if (type === 'number') return 'number'
  if (type === 'boolean') return 'boolean'
  return 'string'
}

export function normalizeSchemaFieldValue(schema: NodeSchema | null | undefined, key: string, value: unknown): any {
  const type = getSchemaFieldType(schema, key)
  if (type === 'multiselect' || type === 'file_list') {
    const values = Array.isArray(value)
      ? value
      : String(value ?? '').split(type === 'file_list' ? /\r?\n/ : ',')
    const out: string[] = []
    const seen = new Set<string>()
    for (const item of values) {
      const text = String(item ?? '').trim()
      if (!text) continue
      const dedupeKey = text.replace(/[\\/]+/g, '/').toLowerCase()
      if (seen.has(dedupeKey)) continue
      seen.add(dedupeKey)
      out.push(text)
    }
    return out
  }

  if (type === 'json') {
    if (typeof value !== 'string') return value
    try {
      return JSON.parse(value)
    } catch {
      return value
    }
  }

  if (value == null) return value

  const valueType = getSchemaValueType(schema, key)
  if (valueType === 'number') {
    if (typeof value === 'number' && Number.isFinite(value)) return value
    if (typeof value === 'string' && value.trim() === '') return ''
    const parsed = Number(value)
    return Number.isFinite(parsed) ? parsed : value
  }

  if (valueType === 'boolean') {
    if (typeof value === 'boolean') return value
    if (typeof value === 'string' && value.trim() === '') return ''
    return isSchemaBooleanValue(value)
  }

  return value
}
