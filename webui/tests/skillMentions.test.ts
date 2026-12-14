import { mentionAt } from '../src/fileMentions'
import { describe, expect, it } from 'vitest'
import { skillSelectionPart, withSkillSelection } from '../src/skillMentions'

describe('skill mentions', () => {
  it('finds the mention under the caret, including an existing suffix', () => {
    expect(mentionAt('@', 1)).toEqual({ start: 0, end: 1, query: '' })
    expect(mentionAt('请用 @node-memory 查询', 8)).toEqual({ start: 3, end: 15, query: 'node' })
    expect(mentionAt('请用＠知识', 5)).toEqual({ start: 2, end: 5, query: '知识' })
  })

  it('does not treat an email, selection or completed token as a mention', () => {
    expect(mentionAt('name@example', 12)).toBeNull()
    expect(mentionAt('@test', 1, 4)).toBeNull()
    expect(mentionAt('@test ', 6)).toBeNull()
  })

  it('keeps text and attachments separate from explicit skill selection', () => {
    const resource = { type: 'resource' as const, resource: { uri: 'file:///a.png' } }
    const selected = withSkillSelection({ role: 'user', parts: [resource] }, ['one', 'two'])
    expect(selected).toEqual({ role: 'user', parts: [resource, { type: 'meta', meta: { requested_skills: ['one', 'two'] } }] })
    expect(typeof selected !== 'string' && skillSelectionPart(selected.parts[1])).toEqual(['one', 'two'])
    expect(withSkillSelection('text @one', [])).toBe('text @one')
  })
})
