import { readFileSync } from 'node:fs'
import { createSSRApp, effectScope, h, nextTick, ref } from 'vue'
import { renderToString } from '@vue/server-renderer'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { MessageEnvelope } from '../src/api'
import { setLocale } from '../src/i18n'
import { useMemoryTurnEntries, type FeedTurnEntry } from '../src/components/memoryFeedTools'
import { useMemoryTurnDetails } from '../src/components/useMemoryTurnDetails'

vi.mock('vue', async original => ({ ...await original<typeof import('vue')>(), onBeforeUnmount: vi.fn() }))
vi.mock('../src/components/MemoryFileDiffDialog.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/ImageLightbox.vue', () => ({ default: { render: () => null } }))
import MemoryMessageFeed from '../src/components/MemoryMessageFeed.vue'
import MemoryTurnGroup from '../src/components/MemoryTurnGroup.vue'

function message(id: string, role: string, text: string): MessageEnvelope {
  return { id, role, parts: [{ type: 'text', text }], created_at: '2026-09-27T00:00:00Z' }
}
function user(id: string, revision = 'v1', running = false): MessageEnvelope {
  return { ...message(id, 'user', `question-${id}`), turn_summary: {
    turn_id: id, revision, running, item_count: 1, tool_count: 1, has_metadata: true,
    progress_segments: [{ after_message_id: null, item_count: 1, tool_count: 1 }],
  } }
}
function turn(userMessage = user('u1')): FeedTurnEntry {
  return useMemoryTurnEntries(ref([userMessage, message('a1', 'assistant', 'final-answer')])).value[0] as FeedTurnEntry
}

afterEach(() => setLocale('en-US'))

describe('lazy process per turn', () => {
  it.each([false, true])('shows persisted whole-turn tokens without expanding details, compact=%s', async compact => {
    setLocale('zh-CN')
    const entry = turn()
    entry.bodyMessages[0]!.token_usage = {
      input_tokens: { total: 12345, reported_rounds: 3 },
      output_tokens: { total: 678, reported_rounds: 3 }, model_round_count: 3,
    }
    const loader = vi.fn()
    const html = await renderToString(createSSRApp({ render: () => h(MemoryTurnGroup, {
      entry, markdownPreview: true, compact, loadTurnDetails: loader,
    }) }))
    expect(html).toContain('本轮输入 Token')
    expect(html).toContain('12,345')
    expect(html).toContain('本轮输出 Token')
    expect(html).toContain('678')
    expect(html.indexOf('final-answer')).toBeLessThan(html.indexOf('本轮输入 Token'))
    expect(html).not.toContain('progress-group-list')
    expect(loader).not.toHaveBeenCalled()
  })

  it('distinguishes zero output, partial reports and missing input usage', async () => {
    setLocale('zh-CN')
    const entry = turn()
    entry.bodyMessages[0]!.token_usage = {
      input_tokens: { total: null, reported_rounds: 0 },
      output_tokens: { total: 0, reported_rounds: 1 }, model_round_count: 2,
    }
    const html = await renderToString(createSSRApp({ render: () => h(MemoryTurnGroup, {
      entry, markdownPreview: true, loadTurnDetails: vi.fn(),
    }) }))
    expect(html).toContain('无用量数据')
    expect(html).toMatch(/<strong[^>]*>0<\/strong>/)
    expect(html).toContain('仅统计已上报的 1/2 轮')
  })

  it('places desktop dialogue times next to copy without visible role headers or legacy turn dropdowns', async () => {
    const html = await renderToString(createSSRApp({ render: () => h(MemoryTurnGroup, {
      entry: turn(), markdownPreview: true, loadTurnDetails: vi.fn(),
    }) }))
    expect(html).toContain('data-turn-key="turn-u1"')
    expect(html).not.toContain('class="turn-head"')
    expect(html).not.toContain('class="turn-message-head"')
    const copyAndTime = /class="[^"]*\bmessage-copy\b[^"]*"[^>]*>[\s\S]*?<\/button>(?:\s|<!--[\s\S]*?-->)*<time class="message-action-time"/g
    expect(html.match(copyAndTime)).toHaveLength(2)
    expect(html.match(/\bmessage-action-button\b/g)).toHaveLength(6)
    expect(html).not.toContain('has-message-time')
    const desktopChatCss = readFileSync(new URL('../src/styles/desktopChat.css', import.meta.url), 'utf8')
    expect(desktopChatCss).toContain('> .feed-parts > .feed-actions .message-action-button {')
    expect(desktopChatCss).not.toContain('message-copy')
  })

  it('keeps persisted answers visible and folds intermediate announcements into Process', async () => {
    const loader = vi.fn()
    const messages = [user('u1', 'v2', true), message('p1', 'assistant_progress', 'first-announcement'),
      message('a1', 'assistant', 'second-announcement'), message('p2', 'assistant_progress', 'third-announcement'),
      message('t1', 'tool', 'hidden-tool-payload'), message('a2', 'assistant', 'last-answer')]
    const entry = useMemoryTurnEntries(ref(messages)).value[0] as FeedTurnEntry
    expect(entry.dialogueMessages.map(message => message.id)).toEqual(['p1', 'a1', 'p2', 'a2'])
    expect(entry.progressMessages.map(message => message.id)).toEqual(['t1'])
    const html = await renderToString(createSSRApp({ render: () => h(MemoryMessageFeed, {
      messages, markdownPreview: true, loadTurnDetails: loader,
    }) }))
    expect(html).not.toContain('first-announcement')
    expect(html).not.toContain('third-announcement')
    const text = ['second-announcement', 'last-answer']
    for (const value of text) expect(html).toContain(value)
    expect(text.map(value => html.indexOf(value))).toEqual(text.map(value => html.indexOf(value)).sort((a, b) => a - b))
    expect(html.match(/class="[^"]*\brole-assistant\b[^"]*"/g)).toHaveLength(2)
    expect(html).not.toContain('hidden-tool-payload')
    expect(loader).not.toHaveBeenCalled()
  })
  it('does not label a completed turn without its own final answer as still waiting after steering', async () => {
    const loadTurnDetails = vi.fn()
    const html = await renderToString(createSSRApp({ render: () => h(MemoryMessageFeed, {
      messages: [user('original'), user('steering'), message('answer', 'assistant', 'steered-answer')],
      markdownPreview: true, loadTurnDetails,
    }) }))
    expect(html).toContain('question-original')
    expect(html).toContain('question-steering')
    expect(html).toContain('steered-answer')
    expect(html).not.toContain('Waiting for final response')
    expect(loadTurnDetails).not.toHaveBeenCalled()
  })

  it('does not fetch details when a running turn receives new progress', async () => {
    const entry = ref(turn(user('u1', 'v1', true)))
    const loader = vi.fn()
    const scope = effectScope()
    scope.run(() => useMemoryTurnDetails(entry, () => loader))
    entry.value = turn(user('u1', 'v2', true))
    await nextTick()
    expect(loader).not.toHaveBeenCalled()
    scope.stop()
  })
  it('renders old and new dialogue bodies without requesting process data', async () => {
    const loadTurnDetails = vi.fn()
    const html = await renderToString(createSSRApp({ render: () => h(MemoryMessageFeed, {
      messages: [user('u1'), message('a1', 'assistant', 'answer-one'), user('u2'), message('a2', 'assistant', 'answer-two')],
      markdownPreview: true, loadTurnDetails,
    }) }))
    expect(html).toContain('answer-one')
    expect(html).toContain('answer-two')
    expect(html.match(/class="turn-group expanded"/g)).toHaveLength(2)
    expect(html).not.toContain('progress-group-list')
    expect(loadTurnDetails).not.toHaveBeenCalled()
  })

  it.each([
    { locale: 'en-US', processing: 'Processing', progress: 'Progress', counts: '1 item · 1 tool', metadata: 'Metadata', assistant: 'Assistant' },
    { locale: 'zh-CN', processing: '处理中', progress: '处理过程', counts: '1 条记录 · 1 次工具调用', metadata: '元数据', assistant: '助手' },
  ] as const)('localizes conversation details in $locale without requesting them automatically', async ({ locale, processing, progress, counts, metadata, assistant }) => {
    setLocale(locale)
    const loadTurnDetails = vi.fn()
    const renderTurn = (running: boolean, compact: boolean) => renderToString(createSSRApp({ render: () => h(MemoryTurnGroup, {
      entry: turn(user('u1', 'v1', running)), markdownPreview: true, compact, loadTurnDetails,
    }) }))
    const mobile = await renderTurn(true, true)
    const desktop = await renderTurn(false, false)
    expect(mobile).toMatch(new RegExp(`class="progress-group-role"[^>]*>${processing}<`))
    expect(desktop).toMatch(new RegExp(`class="progress-group-role"[^>]*>${progress}<`))
    for (const html of [mobile, desktop]) {
      for (const label of [counts, metadata, assistant, 'final-answer']) expect(html).toContain(label)
      expect(html).not.toContain('progress-group-list')
    }
    expect(loadTurnDetails).not.toHaveBeenCalled()
  })

  it('loads the clicked older turn once and keeps it when a newer turn arrives', async () => {
    const entry = ref(turn())
    const loader = vi.fn().mockResolvedValue([user('u1'), message('p1', 'assistant_progress', 'process-detail'), message('a1', 'assistant', 'final-answer')])
    const scope = effectScope()
    const state = scope.run(() => useMemoryTurnDetails(entry, () => loader))!
    expect(loader).not.toHaveBeenCalled()
    await state.load()
    expect(loader).toHaveBeenCalledExactlyOnceWith('u1')
    expect(state.displayEntry.value.dialogueMessages[0]?.id).toBe('p1')
    entry.value = { ...turn(), startIndex: 10 }
    await nextTick()
    await state.load()
    expect(loader).toHaveBeenCalledTimes(1)
    scope.stop()
  })

  it('shows errors and retries explicitly after a failed load', async () => {
    const loader = vi.fn().mockRejectedValueOnce(new Error('connection failed')).mockResolvedValue([user('u1')])
    const scope = effectScope()
    const state = scope.run(() => useMemoryTurnDetails(ref(turn()), () => loader))!
    await expect(state.load()).rejects.toThrow('connection failed')
    expect(state.loaded.value).toBe(false)
    expect(state.error.value).toBe('connection failed')
    await state.load()
    expect(state.loaded.value).toBe(true)
    expect(state.error.value).toBe('')
    scope.stop()
  })

  it('rejects an obsolete detail response after a revision change', async () => {
    let finishOld!: (messages: MessageEnvelope[]) => void
    const loader = vi.fn().mockImplementationOnce(() => new Promise(resolve => { finishOld = resolve }))
      .mockResolvedValue([user('u1', 'v2'), message('p2', 'assistant_progress', 'new-process')])
    const entry = ref(turn())
    const scope = effectScope()
    const state = scope.run(() => useMemoryTurnDetails(entry, () => loader))!
    const oldRequest = state.load()
    entry.value = turn(user('u1', 'v2'))
    await nextTick()
    await state.load()
    finishOld([user('u1'), message('p1', 'assistant_progress', 'old-process')])
    await oldRequest
    expect(state.displayEntry.value.dialogueMessages[0]?.id).toBe('p2')
    scope.stop()
  })
})
