import { nodeSchemaLabels } from './nodeSchemaLabels'
import { nodeSchemaAudio } from './nodeSchemaAudio'
import { nodeSchemaDescriptions } from './nodeSchemaDescriptions'
import { nodeSchemaOptions } from './nodeSchemaOptions'

export const schemaCatalogs = {
  label: { ...nodeSchemaLabels, ...nodeSchemaAudio },
  description: nodeSchemaDescriptions,
  option: { ...nodeSchemaOptions, ...nodeSchemaAudio },
}
const entries = Object.entries(schemaCatalogs).flatMap(([kind, messages]) =>
  Object.entries(messages).map(([source, pair]) => [`nodeSchema.${kind}.${source}`, pair] as const),
)
export const schemaEn = Object.fromEntries(entries.map(([key, pair]) => [key, pair[0]]))
export const schemaZh = Object.fromEntries(entries.map(([key, pair]) => [key, pair[1]]))
