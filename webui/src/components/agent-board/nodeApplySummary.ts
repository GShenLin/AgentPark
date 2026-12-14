import { t } from '../../i18n'
import { schemaText } from '../../i18n/nodeSchema'
import type { NodeConfigChangeResponse } from '../../api'

export function formatNodeConfigChangeSummary(result: NodeConfigChangeResponse | void): string {
  if (!result) return t('nodeUi.applied')
  const changedFields = Array.isArray(result.changed_fields) ? result.changed_fields.map((item) => String(item)).filter(Boolean) : []
  const changedText = changedFields.length ? summarizeFields(changedFields) : t('nodeUi.noFieldsChanged')
  const effective = formatEffective(result.effective)
  const warnings = Array.isArray(result.warnings) ? result.warnings.map((item) => String(item || '').trim()).filter(Boolean) : []
  const warningText = warnings.length ? ` ${warnings.slice(0, 2).join(' ')}` : ''
  return t('nodeUi.applySummary', { changed: changedText, effective }) + warningText
}

export function normalizeApplyError(error: unknown): string {
  const message = error instanceof Error ? error.message : String(error || t('nodeUi.applyFailed'))
  const trimmed = message.trim()
  const withoutHttpPrefix = trimmed.replace(/^HTTP\s+\d+:\s*/i, '').trim()
  return withoutHttpPrefix || trimmed || t('nodeUi.applyFailed')
}

function summarizeFields(fields: string[]) {
  const visible = fields.slice(0, 4)
  const suffix = fields.length > visible.length ? t('nodeUi.moreFields', { count: fields.length - visible.length }) : ''
  return t('nodeUi.fieldsChanged', { count: fields.length, fields: visible.map(field => schemaText(field)).join(', '), suffix })
}

function formatEffective(value: unknown) {
  const text = String(value || '').trim()
  if (text === 'next_agent_run') return t('nodeUi.nextRun')
  return !text || text === 'immediate' ? t('nodeUi.immediate') : text
}
