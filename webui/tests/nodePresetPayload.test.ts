import { describe, expect, it } from 'vitest'
import { buildPresetFields, parsePresetEventRules } from '../src/components/settings/nodePresetPayload'

describe('expert preset save', () => {
  it('keeps untouched values and saves explicit edits to previously absent fields', () => {
    const saved = { provider_id: 'old', system_prompt: 'keep', tools: ['One', 'one'] }
    const draft = { ...saved, provider_id: 'new', video_duration: '9', skills: [] }
    const result = buildPresetFields(saved, draft, ['provider_id', 'video_duration'], {
      tools: { type: 'multiselect' }, video_duration: { type: 'number' },
    })
    expect(result).toEqual({
      fields: { provider_id: 'new', tools: ['One', 'one'], video_duration: 9 },
      instruction: '', system_prompt: 'keep',
    })
  })

  it('preserves event objects and rejects invalid edits', () => {
    for (const rules of [{}, { OnInput: [{ action: 'context.produce' }] }]) {
      expect(parsePresetEventRules(JSON.stringify(rules))).toEqual(rules)
    }
    for (const invalid of ['null', '[]', '[1]', 'false', '"rules"', '{']) {
      expect(() => parsePresetEventRules(invalid)).toThrow()
    }
  })
})
