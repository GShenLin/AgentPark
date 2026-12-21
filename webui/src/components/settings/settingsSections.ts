import { computed, type Ref } from 'vue'
import type { SettingsSectionInfo } from '../../settingsApi'
import { t } from '../../i18n'
import type { DesktopSettingsShortcut, DirectorySettingsSection } from '../../workspaceDirectoryFeatures'
import { MCP_SETTINGS_SECTION } from './mcpSettingsDocument'

export const DEFAULT_SETTINGS_SECTIONS: SettingsSectionInfo[] = [
  { id: 'computer-use', label: 'Computer Use', path: 'config/computer-use.local.json', filename: 'computer-use.local.json' },
  { id: 'group', label: 'Group', path: 'config/group.json', filename: 'group.json' },
  { id: 'toolsets', label: 'Toolset', path: 'config/toolsets.json', filename: 'toolsets.json' },
  {
    id: 'model-provider',
    label: 'modelProvider',
    path: 'config/modelProvider.json',
    filename: 'modelProvider.json',
  },
  {
    id: 'defaults',
    label: 'Default settings',
    path: 'config/config.json',
    filename: 'config.json',
  },
  {
    id: 'companion',
    label: 'Companion',
    path: 'memories/companion/config.json',
    filename: 'config.json',
  },
  {
    id: 'events',
    label: 'Runtime Events',
    path: 'config/events.json',
    filename: 'events.json',
  },
]

export const SECTION_MESSAGE_KEYS: Record<string, string> = {
  'computer-use': 'settings.computerUse',
  knowledge: 'settings.knowledge',
  'local-model': 'settings.localModel',
  skills: 'settings.skills',
  'peer-network': 'settings.peerNetwork',
  'node-sync': 'settings.nodeSync',
  group: 'settings.groups',
  toolsets: 'settings.toolsets',
  [MCP_SETTINGS_SECTION]: 'mcpSettings.title',
  authorization: 'settings.authorization',
  'model-provider': 'settings.modelProvider',
  'context-compaction': 'conversation.title',
  'long-term-memory': 'longMemory.title',
  gateway: 'settings.gateway',
  billing: 'gateway.billingTitle',
  harness: 'settings.harness',
  defaults: 'settings.defaults',
  companion: 'settings.companion',
  events: 'settings.runtimeEvents',
  'provider-test': 'settings.providerTest',
  pressure: 'settings.pressure',
  'tool-stats': 'settings.statistics',
  'node-preset-editor': 'settings.nodePreset',
  exit: 'settings.exit',
  'software-update': 'settings.softwareUpdate',
  preferences: 'settings.preferences',
  language: 'personal.language',
  theme: 'settings.theme',
  voice: 'settings.voice',
  'anim-editor': 'settings.animationEditor',
}

export const virtualSettingsSections = new Set([
  'local-model', 'skills', 'node-sync', 'knowledge', 'harness', 'peer-network', 'authorization',
  'gateway', 'billing', 'provider-test', 'pressure', 'tool-stats', 'node-preset-editor', 'software-update',
  'language', 'preferences', 'exit',
])

export type FocusedSettingsSection = DesktopSettingsShortcut | DirectorySettingsSection | 'theme' | 'preferences'

const SETTINGS_GROUPS = [
  { key: 'models', ids: ['model-provider', 'local-model', 'node-preset-editor', 'context-compaction', 'long-term-memory', 'defaults'] },
  { key: 'capabilities', ids: ['group', 'harness', 'computer-use', 'toolsets', MCP_SETTINGS_SECTION, 'skills', 'knowledge', 'anim-editor'] },
  { key: 'connections', ids: ['authorization', 'gateway', 'peer-network', 'node-sync'] },
  { key: 'diagnostics', ids: ['provider-test', 'pressure', 'tool-stats', 'events'] },
  { key: 'system', ids: ['preferences', 'language', 'theme', 'voice', 'software-update', 'exit'] },
]
const groupedSectionIds = new Set(SETTINGS_GROUPS.flatMap(group => group.ids))

export function settingsSectionLabel(section: SettingsSectionInfo) {
  const key = SECTION_MESSAGE_KEYS[section.id]
  return key ? t(key) : section.label
}

export function settingsWarningLabel(warning: string) {
  const inlinePreset = 'Companion contains inline Preset settings. Select a Preset and save to replace '
    + 'those settings with the selected Preset; node identity and working path are preserved.'
  return warning === inlinePreset ? t('settingsDetail.companionInlinePreset') : warning
}

export function groupSettingsSections(sections: readonly SettingsSectionInfo[]) {
  const byId = new Map(sections.map(section => [section.id, section]))
  return [
    ...SETTINGS_GROUPS.map(({ key, ids }) => ({
      key,
      sections: ids.flatMap(id => byId.get(id) ?? []),
    })),
    { key: 'other', sections: sections.filter(section => !groupedSectionIds.has(section.id)) },
  ].filter(group => group.sections.length > 0)
}

export function useSettingsSections(sections: Ref<SettingsSectionInfo[]>) {
  return computed<SettingsSectionInfo[]>(() => {
    const base = sections.value.slice()
    base.splice(Math.max(0, base.findIndex(item => item.id === 'model-provider') + 1), 0,
      { id: 'local-model', label: '本地服务', path: 'config/localModel.json', filename: 'localModel.json' })
    base.push({ id: 'harness', label: 'Harness', path: '', filename: '' })
    base.push({ id: MCP_SETTINGS_SECTION, label: 'MCP Servers', path: '', filename: '' })
    base.push({ id: 'context-compaction', label: 'Context compaction', path: 'config/config.json', filename: 'config.json' })
    base.push({ id: 'long-term-memory', label: 'Node long-term memory', path: 'config/config.json', filename: 'config.json' })
    base.push({ id: 'knowledge', label: 'Knowledge', path: t('settings.knowledgeDescription'), filename: '' })
    base.push({ id: 'skills', label: 'Skill management', path: t('settings.skillsDescription'), filename: '' })
    base.push({ id: 'peer-network', label: '设备互联', path: '', filename: '' })
    base.push({ id: 'node-sync', label: t('settings.nodeSync'), path: '', filename: '' })
    base.push({ id: 'language', label: t('personal.language'), path: '', filename: '' })
    base.push({ id: 'preferences', label: t('settings.preferences'), path: '', filename: '' })
    base.push({ id: 'billing', label: t('gateway.billingTitle'), path: '', filename: '' })
    if (!base.some((item) => item.id === 'authorization')) {
      base.unshift({
        id: 'authorization',
        label: 'Authorization',
        path: '.auth/access-control.json',
        filename: 'access-control.json',
      })
    }
    if (!base.some((item) => item.id === 'gateway')) {
      base.splice(Math.min(1, base.length), 0, {
        id: 'gateway',
        label: 'Gateway',
        path: 'config/publicGateway.json · .auth/gateway/keys.json',
        filename: 'publicGateway.json',
      })
    }
    if (!base.some((item) => item.id === 'provider-test')) {
      base.push({
        id: 'provider-test',
        label: 'Test',
        path: 'config/ProviderLimit.json',
        filename: 'ProviderLimit.json',
      })
    }
    if (!base.some((item) => item.id === 'pressure')) {
      base.push({
        id: 'pressure',
        label: 'Pressure',
        path: 'config/modelProvider.json',
        filename: '',
      })
    }
    if (!base.some((item) => item.id === 'tool-stats')) {
      base.push({
        id: 'tool-stats',
        label: 'Static',
        path: '.cache/tool_stats',
        filename: 'summary.json',
      })
    }
    if (!base.some((item) => item.id === 'node-preset-editor')) {
      base.push({
        id: 'node-preset-editor',
        label: 'Expert Presets',
        path: 'agent/*.json',
        filename: '*.json',
      })
    }
    base.push({ id: 'software-update', label: t('settings.softwareUpdate'), path: '', filename: '' })
    if (!base.some((item) => item.id === 'exit')) {
      base.push({
        id: 'exit',
        label: 'Exit',
        path: t('settings.backendDescription'),
        filename: '',
      })
    }
    return base
  })
}
