import type { AgentProfileEditorPayload } from '../../api'
import { normalizeSchemaFieldValue } from '../../composables/nodeSchemaFields'
import { t } from '../../i18n'

export function parsePresetEventRules(content: string): AgentProfileEditorPayload['node_preset']['event_rules'] {
  const rules = JSON.parse(content)
  if (!rules || typeof rules !== 'object' || Array.isArray(rules)) {
    throw new Error(t('settingsDetail.eventRulesObjectRequired'))
  }
  return rules
}

export function buildPresetFields(
  saved: Record<string, unknown>,
  draft: Record<string, unknown>,
  editedKeys: string[],
  schema: Parameters<typeof normalizeSchemaFieldValue>[0],
) {
  const values = { ...saved }
  for (const key of editedKeys) {
    values[key] = normalizeSchemaFieldValue(schema, key, draft[key])
  }
  const { instruction = '', system_prompt = '', ...fields } = values
  if (typeof instruction !== 'string') throw new Error('Instruction must be text.')
  if (typeof system_prompt !== 'string') throw new Error('System prompt must be text.')
  return { fields, instruction, system_prompt }
}
