import { t } from '../../i18n'

export const MCP_SETTINGS_SECTION = 'mcp-servers'

function isRecord(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value)
}

function formatJson(data: Record<string, unknown>) {
  return `${JSON.stringify(data, null, 2)}\n`
}

export function mcpSettingsContent(defaults: Record<string, unknown>) {
  return formatJson({ mcpServers: defaults.mcpServers ?? {} })
}

export function mergeMcpSettings(
  content: string, originalDefaults: Record<string, unknown>, currentDefaults: Record<string, unknown>,
) {
  const parsed: unknown = JSON.parse(content)
  if (!isRecord(parsed) || Object.keys(parsed).length !== 1 || !isRecord(parsed.mcpServers)
    || Object.entries(parsed.mcpServers).some(([name, server]) => !name.trim() || !isRecord(server))) {
    throw new Error(t('mcpSettings.invalidDocument'))
  }
  if (mcpSettingsContent(originalDefaults) !== mcpSettingsContent(currentDefaults)) {
    throw new Error(t('mcpSettings.changed'))
  }
  return formatJson({ ...currentDefaults, mcpServers: parsed.mcpServers })
}
