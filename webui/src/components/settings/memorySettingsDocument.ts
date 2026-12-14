import { t } from '../../i18n'

const memoryFields = {
  'context-compaction': 'conversationContext',
  'long-term-memory': 'longTermMemory',
} as const
const memoryKeys = new Set<string>(Object.values(memoryFields))

export function isMemorySettingsSection(section: string): section is keyof typeof memoryFields {
  return Object.prototype.hasOwnProperty.call(memoryFields, section)
}

export function projectDefaults(section: string, data: Record<string, unknown>): Record<string, unknown> {
  if (isMemorySettingsSection(section)) {
    const key = memoryFields[section]
    return { [key]: data[key] ?? {} }
  }
  return Object.fromEntries(Object.entries(data).filter(([key]) => !memoryKeys.has(key)))
}

export function mergeDefaults(section: string, edited: Record<string, unknown>, current: Record<string, unknown>) {
  if (isMemorySettingsSection(section)) {
    const key = memoryFields[section]
    const value = edited[key]
    if (Object.keys(edited).length !== 1 || !value || typeof value !== 'object' || Array.isArray(value)) {
      throw new Error(t('settings.invalidJson'))
    }
    return { ...current, [key]: value }
  }
  if (Object.keys(edited).some(key => memoryKeys.has(key))) {
    throw new Error(t('settings.invalidJson'))
  }
  const memorySettings = Object.fromEntries(Object.entries(current).filter(([key]) => memoryKeys.has(key)))
  return { ...edited, ...memorySettings }
}
