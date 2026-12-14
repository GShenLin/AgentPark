import { createSSRApp, h, ref } from 'vue'
import { renderToString } from '@vue/server-renderer'
import { describe, expect, it, vi } from 'vitest'
import type { MemoryTurnSummary, MessageEnvelope } from '../src/apiTypes'
import { useMemoryTurnEntries, type FeedTurnEntry } from '../src/components/memoryFeedTools'
import { memoryTurnSegments, type TurnProgressBlock } from '../src/components/memoryTurnSegments'

vi.mock('../src/components/MemoryFileDiffDialog.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/ImageLightbox.vue', () => ({ default: { render: () => null } }))
import MemoryTurnGroup from '../src/components/MemoryTurnGroup.vue'

const message = (id: string, role: string): MessageEnvelope => ({ id, role, parts: [{ type: 'text', text: `body-${id}` }] })
const body = [message('t1', 'tool'), message('p1', 'assistant_progress'), message('t2', 'tool'),
  message('c1', 'commentary'), message('a1', 'assistant')]
const summary: MemoryTurnSummary = {
  turn_id: 'u1', revision: 'v1', running: true, item_count: 3, tool_count: 3, has_metadata: false,
  progress_segments: [
    { after_message_id: null, item_count: 1, tool_count: 1 },
    { after_message_id: 'p1', item_count: 2, tool_count: 2 },
    { after_message_id: 'a1', item_count: 0, tool_count: 0 },
  ],
}
function turn(messages: MessageEnvelope[], state = summary): FeedTurnEntry {
  return useMemoryTurnEntries(ref([{ ...message('u1', 'user'), turn_summary: state }, ...messages])).value[0] as FeedTurnEntry
}
const progress = (blocks: ReturnType<typeof memoryTurnSegments>) => blocks.filter((b): b is TurnProgressBlock => b.type === 'progress_group')

describe('persisted answer processing containers', () => {
  it('collects all intermediate dialogue and tools before the persisted final', () => {
    const blocks = memoryTurnSegments(turn(body), summary, true)
    expect(blocks.map(b => b.type === 'message' ? b.message.id : b.messages.map(m => m.id))).toEqual([
      ['t1', 'p1', 't2', 'c1'], 'a1', [],
    ])
    expect(progress(blocks).map(b => [b.completed, b.processing])).toEqual([[true, false], [false, true]])
  })

  it('keeps stable keys and per-segment counts before and after lazy details load', () => {
    const lazy = memoryTurnSegments(turn([body[1]!, body[4]!]), summary, false)
    const loaded = memoryTurnSegments(turn(body), summary, true)
    expect(lazy.map(b => b.key)).toEqual(loaded.map(b => b.key))
    expect(progress(lazy).map(b => b.lazyLoad)).toEqual([true, false])
    expect(progress(lazy).map(b => b.summary?.item_count)).toEqual([4, 0])
    expect(progress(lazy)[0]?.summary?.tool_count).toBe(3)
    expect(progress(loaded).every(b => !b.lazyLoad)).toBe(true)
  })

  it('keeps later uncommitted work visible without changing completed containers', () => {
    const before = progress(memoryTurnSegments(turn(body), summary, true))
    const next: MemoryTurnSummary = { ...summary, revision: 'v2', progress_segments: [
      ...summary.progress_segments.slice(0, 2),
      { after_message_id: 'a1', item_count: 1, tool_count: 0 },
      { after_message_id: 'p2', item_count: 0, tool_count: 0 },
    ] }
    const after = progress(memoryTurnSegments(turn([...body, message('t3', 'tool'), message('p2', 'assistant_progress')], next), next, true))
    expect(after[0]).toEqual(before[0])
    expect(after[1]?.key).toBe(before[1]?.key)
    expect(after[1]?.sealed).toBe(true)
    expect(after[1]?.messages.map(m => m.id)).toEqual(['t3'])
    expect(after[1]?.completed).toBe(false)
    expect(after[2]?.processing).toBe(true)
  })

  it('preserves the current presentation until a final record exists, even when stopped', () => {
    for (const running of [true, false]) {
      const state = { ...summary, running }
      const blocks = memoryTurnSegments(turn(body.slice(0, -1), state), state, true)
      expect(blocks.map(b => b.type === 'message' ? b.message.id : b.messages.map(m => m.id)))
        .toEqual([['t1'], 'p1', ['t2', 'c1']])
      expect(progress(blocks).every(b => !b.completed)).toBe(true)
    }
  })

  it('creates a separate container for each persisted answer and replaces live disclosure keys', () => {
    const live = memoryTurnSegments(turn(body.slice(0, -1)), summary, true)
    const blocks = memoryTurnSegments(turn([...body, message('p2', 'assistant_progress'), message('a2', 'agent')]), summary, true)
    expect(blocks.map(b => b.type === 'message' ? b.message.id : b.messages.map(m => m.id)))
      .toEqual([['t1', 'p1', 't2', 'c1'], 'a1', ['p2'], 'a2', []])
    expect(progress(blocks)[0]?.key).not.toBe(progress(live)[0]?.key)
  })

  it('omits empty completed segments and keeps system, metadata and voice outside processing', () => {
    const done = { ...summary, running: false }
    const blocks = memoryTurnSegments(turn([...body, message('s1', 'system'), message('m1', 'metadata'),
      message('v1', 'voice'), message('a2', 'assistant')], done), done, true)
    expect(progress(blocks).map(b => b.messages.map(m => m.id))).toEqual([['t1', 'p1', 't2', 'c1']])
    expect(blocks.filter(b => b.type === 'message').map(b => b.message.id)).toEqual(['a1', 's1', 'a2'])
    expect(progress(blocks).every(b => !b.processing)).toBe(true)
  })

  it.each([false, true])('renders collapsed summaries above their assistants, compact=%s', async compact => {
    const loadTurnDetails = vi.fn()
    const html = await renderToString(createSSRApp({ render: () => h(MemoryTurnGroup, {
      entry: turn([body[1]!, body[4]!]), markdownPreview: true, compact, loadTurnDetails,
    }) }))
    expect(html).not.toContain('body-p1')
    expect(html.indexOf('4 items')).toBeLessThan(html.indexOf('body-a1'))
    expect(html.indexOf('Processing')).toBeGreaterThan(html.indexOf('body-a1'))
    expect(html).not.toContain('progress-group-list')
    expect(loadTurnDetails).not.toHaveBeenCalled()
  })
})
