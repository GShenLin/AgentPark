import { describe, expect, it } from 'vitest'
import { parseConversationExport } from './conversationImportApi'

describe('conversation export catalog', () => {
  it('retains raw branches and unknown structured fields when selecting an export', () => {
    const raw = { id: 'gpt-1', title: '中文会话', mapping: { a: { message: { text: 'original' } } }, unknown: ['keep', 42] }
    const parsed = parseConversationExport(JSON.stringify([raw]), 'chatgpt_file')
    expect(parsed[0]?.raw).toEqual(raw)
    expect(parsed[0]?.title).toBe('中文会话')
  })
  it('reads Claude names and UUIDs without converting message content', () => {
    const raw = { uuid: 'claude-1', name: 'Claude chat', chat_messages: [{ uuid: 'm', text: '原文' }] }
    expect(parseConversationExport(JSON.stringify([raw]), 'claude_file')[0]?.raw).toEqual(raw)
  })
  it('rejects duplicate identifiers, malformed exports and summary-only objects', () => {
    for (const value of [{ summary: 'text' }, [], [{ title: 'no id' }], [
      { id: 'same', title: 'one' }, { id: 'same', title: 'two' },
    ]]) expect(() => parseConversationExport(JSON.stringify(value), 'chatgpt_file')).toThrow()
  })
})
