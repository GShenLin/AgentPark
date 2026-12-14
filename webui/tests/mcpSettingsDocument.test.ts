import { ref } from 'vue'
import { expect, test } from 'vitest'
import { t } from '../src/i18n'
import { MCP_SETTINGS_SECTION, mcpSettingsContent, mergeMcpSettings } from '../src/components/settings/mcpSettingsDocument'
import { DEFAULT_SETTINGS_SECTIONS, groupSettingsSections, settingsSectionLabel, useSettingsSections } from '../src/components/settings/settingsSections'

test('MCP servers appear in Tools and knowledge for the shared settings navigation', () => {
  const sections = useSettingsSections(ref(DEFAULT_SETTINGS_SECTIONS)).value
  const group = groupSettingsSections(sections).find(item => item.key === 'capabilities')
  const mcp = group?.sections.find(section => section.id === MCP_SETTINGS_SECTION)
  expect(mcp && settingsSectionLabel(mcp)).toBe(t('mcpSettings.title'))
})

test('editing MCP shows only servers and preserves newer unrelated defaults when saving', () => {
  const server = { transport: 'stdio', command: 'example', args: ['--port', '9000'] }
  const original = { mcpServers: { demo: server }, server: { port: 8766 } }
  const current = { ...original, server: { port: 8788 }, undo: { maxSteps: 5 } }
  expect(JSON.parse(mcpSettingsContent(original))).toEqual({ mcpServers: original.mcpServers })
  const edited = { demo: { ...server, label: 'Demo' } }
  const result = mergeMcpSettings(JSON.stringify({ mcpServers: edited }), original, current)
  expect(JSON.parse(result)).toEqual({ ...current, mcpServers: edited })
})

test('MCP save rejects stale server configurations and malformed advanced edits', () => {
  const defaults = { mcpServers: { demo: { transport: 'stdio' } } }
  const clear = mcpSettingsContent({})
  expect(() => mergeMcpSettings(clear, defaults, { mcpServers: {} })).toThrow(t('mcpSettings.changed'))
  expect(() => mergeMcpSettings('{"mcpServers":{"demo":"stdio"}}', defaults, defaults)).toThrow(t('mcpSettings.invalidDocument'))
  expect(JSON.parse(mergeMcpSettings(clear, defaults, defaults))).toEqual({ mcpServers: {} })
})
