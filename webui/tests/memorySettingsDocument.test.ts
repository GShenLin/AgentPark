import { ref } from 'vue'
import { describe, expect, it } from 'vitest'
import { mergeDefaults, projectDefaults } from '../src/components/settings/memorySettingsDocument'
import { DEFAULT_SETTINGS_SECTIONS, groupSettingsSections, useSettingsSections } from '../src/components/settings/settingsSections'

const config = {
  server: { port: 8788 },
  conversationContext: { profile_id: 'ConversationCompaction' },
  longTermMemory: { enabled: true },
}

describe('memory settings sections', () => {
  it('shows both pages under Models and agents and scopes their JSON documents', () => {
    const sections = useSettingsSections(ref(DEFAULT_SETTINGS_SECTIONS)).value
    const models = groupSettingsSections(sections).find(group => group.key === 'models')
    expect(models?.sections.map(section => section.id)).toEqual(
      expect.arrayContaining(['context-compaction', 'long-term-memory']),
    )
    expect(projectDefaults('defaults', config)).toEqual({ server: config.server })
    expect(projectDefaults('context-compaction', config)).toEqual({ conversationContext: config.conversationContext })
    expect(projectDefaults('long-term-memory', config)).toEqual({ longTermMemory: config.longTermMemory })
  })

  it('keeps the current settings from the other pages when saving', () => {
    expect(mergeDefaults('long-term-memory', { longTermMemory: { enabled: false } }, config))
      .toEqual({ ...config, longTermMemory: { enabled: false } })
    expect(mergeDefaults('defaults', { server: { port: 8888 } }, config))
      .toEqual({ ...config, server: { port: 8888 } })
    expect(() => mergeDefaults('context-compaction', config, config)).toThrow()
    expect(() => mergeDefaults('defaults', config, config)).toThrow()
  })
})
