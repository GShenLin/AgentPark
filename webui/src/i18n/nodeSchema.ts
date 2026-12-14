import { t, type MessageParameters } from './index'
import { schemaCatalogs } from './locales/schemaCatalogs'

export type SchemaMessage = { key: string; parameters?: MessageParameters }

export function readSchemaMessage(value: unknown): SchemaMessage | undefined {
  if (value === undefined) return undefined
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new TypeError('Schema message must be an object')
  const message = value as Record<string, unknown>
  if (typeof message.key !== 'string' || !message.key.trim()) throw new TypeError('Schema message key must be a non-empty string')
  if (message.parameters === undefined) return { key: message.key }
  if (!message.parameters || typeof message.parameters !== 'object' || Array.isArray(message.parameters)) throw new TypeError('Schema message parameters must be an object')
  const parameters: MessageParameters = {}
  for (const [key, parameter] of Object.entries(message.parameters)) {
    if (typeof parameter !== 'string' && (typeof parameter !== 'number' || !Number.isFinite(parameter))) throw new TypeError(`Invalid schema message parameter: ${key}`)
    parameters[key] = parameter
  }
  return { key: message.key, parameters }
}

/** Exact source catalogs for built-in schema presentation, never config values.
 * Dynamic/extension schemas can supply explicit message keys and parameters.
 * Unknown external prose is retained verbatim, rather than guessed or rewritten.
 */
export function schemaText(source: string, kind: 'label' | 'description' | 'option' = 'label', message?: SchemaMessage): string {
  if (message) return t(message.key, message.parameters)
  return Object.prototype.hasOwnProperty.call(schemaCatalogs[kind], source)
    ? t(`nodeSchema.${kind}.${source}`) : source
}

export function providerFeatureHint(label: string, feature: { supported?: boolean; values?: unknown[]; requires?: string }): string {
  const values = (feature.values || []).map(value => schemaText(String(value), 'option')).join(', ')
  if (feature.supported) return t('nodeUi.featureSupported', { label, values: values ? ` (${values})` : '' })
  return t('nodeUi.featureUnsupported', { label }) + (feature.requires ? ` ${t('nodeUi.featureRequires', { requires: feature.requires })}` : '')
}
