import { readonly, ref } from 'vue'
import enUS from './locales/en-US'
import zhCN from './locales/zh-CN'
import { workspaceEnhancementsEn, workspaceEnhancementsZh } from './locales/workspaceEnhancements'
import type { LocaleDefinition, MessageParameters, SupportedLocale } from './types'

const STORAGE_KEY = 'agentpark.locale'

const enLocale: LocaleDefinition = {
  ...enUS,
  messages: { ...enUS.messages, ...workspaceEnhancementsEn },
}
const zhLocale: LocaleDefinition = {
  ...zhCN,
  messages: { ...zhCN.messages, ...workspaceEnhancementsZh },
}

export const localeDefinitions = [enLocale, zhLocale] as const satisfies readonly LocaleDefinition[]
const definitionByCode = new Map(localeDefinitions.map((definition) => [definition.code, definition]))

function isSupportedLocale(value: unknown): value is SupportedLocale {
  return typeof value === 'string' && definitionByCode.has(value as SupportedLocale)
}

function detectInitialLocale(): SupportedLocale {
  if (typeof window === 'undefined') return 'en-US'
  try {
    const stored = window.localStorage.getItem(STORAGE_KEY)
    if (isSupportedLocale(stored)) return stored
  } catch {
    // Browser privacy settings may make localStorage unavailable.
  }
  return window.navigator?.language?.toLowerCase().startsWith('zh') ? 'zh-CN' : 'en-US'
}

const activeLocale = ref<SupportedLocale>(detectInitialLocale())

function applyDocumentLanguage(locale: SupportedLocale) {
  if (typeof document !== 'undefined') document.documentElement.lang = locale
}

function interpolate(message: string, parameters: MessageParameters = {}) {
  return message.replace(/\{([A-Za-z0-9_]+)\}/g, (placeholder, key: string) => {
    const value = parameters[key]
    return value === undefined ? placeholder : String(value)
  })
}

export function t(key: string, parameters?: MessageParameters) {
  const definition = definitionByCode.get(activeLocale.value) || enLocale
  const fallback = enLocale.messages[key]
  return interpolate(definition.messages[key] ?? fallback ?? key, parameters)
}

export function setLocale(locale: SupportedLocale) {
  if (!isSupportedLocale(locale)) return
  activeLocale.value = locale
  applyDocumentLanguage(locale)
  try {
    window.localStorage.setItem(STORAGE_KEY, locale)
  } catch {
    // The active in-memory locale still applies when storage is unavailable.
  }
}

export function initializeI18n() {
  applyDocumentLanguage(activeLocale.value)
  if (typeof window === 'undefined') return () => undefined
  const onStorage = (event: StorageEvent) => {
    if (event.key === STORAGE_KEY && isSupportedLocale(event.newValue)) {
      activeLocale.value = event.newValue
      applyDocumentLanguage(event.newValue)
    }
  }
  window.addEventListener('storage', onStorage)
  return () => window.removeEventListener('storage', onStorage)
}

export function useI18n() {
  return {
    locale: readonly(activeLocale),
    localeDefinitions,
    setLocale,
    t,
  }
}

export type { LocaleDefinition, MessageParameters, SupportedLocale } from './types'
