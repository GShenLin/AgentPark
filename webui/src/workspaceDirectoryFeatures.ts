export const DESKTOP_SETTINGS_SHORTCUTS = {
  'model-provider': 'settings.modelProvider',
  'peer-network': 'personal.deviceCenter',
} as const

export type DesktopSettingsShortcut = keyof typeof DESKTOP_SETTINGS_SHORTCUTS

export function isDesktopSettingsShortcut(id: string): id is DesktopSettingsShortcut {
  return Object.prototype.hasOwnProperty.call(DESKTOP_SETTINGS_SHORTCUTS, id)
}

export const workspaceDirectoryFeatures = {
  skills: { label: 'settings.skills', section: 'skills' },
  gateway: { label: 'settings.gateway', section: 'gateway' },
  billing: { label: 'gateway.billingTitle', section: 'billing' },
  presets: { label: 'settings.nodePreset', section: 'node-preset-editor' },
  schedule: { label: 'nodeCron.title', section: null },
} as const

export type WorkspaceDirectoryFeatureId = keyof typeof workspaceDirectoryFeatures
export type DesktopWorkspacePanelId = WorkspaceDirectoryFeatureId | DesktopSettingsShortcut | 'settings'
type WorkspaceDirectoryFeature = typeof workspaceDirectoryFeatures[WorkspaceDirectoryFeatureId]
export type DirectorySettingsSection = NonNullable<WorkspaceDirectoryFeature['section']>

export const directorySettingsSections = new Set<string>(
  Object.values(workspaceDirectoryFeatures).flatMap(({ section }) => section ? [section] : []),
)
