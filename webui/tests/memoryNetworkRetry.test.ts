// @vitest-environment happy-dom
import { expect, test, vi } from 'vitest'
import { createApp, h, nextTick, ref } from 'vue'
import type { LiveActivityBlock, MessageEnvelope } from '../src/api'
import MemoryMessageFeed from '../src/components/MemoryMessageFeed.vue'
import MemoryNetworkRetry from '../src/components/MemoryNetworkRetry.vue'
import ToolActivityBadge from '../src/components/agent-board/ToolActivityBadge.vue'
import { formatLiveActivity, readNetworkRetry } from '../src/liveActivity'
import { setLocale } from '../src/i18n'

test('recalculates the countdown from the deadline and replaces the previous timer', async () => {
  vi.useFakeTimers()
  vi.setSystemTime(10000)
  const block = { id: 'network_retry:current', type: 'network_retry', response_id: 'user-1',
    status: 'in_progress', label: 'Retrying', details: { error: 'HTTP 503', attempt: 1, max_retries: 5, retry_at_ms: 11400 } }
  const retry = ref(readNetworkRetry([block])!)
  const root = document.createElement('div')
  const app = createApp({render: () => h(MemoryNetworkRetry, { retry: retry.value })})
  try {
    expect(retry.value.userMessageId).toBe('user-1')
    expect(readNetworkRetry([{ ...block, response_id: '' }])).toBeNull()
    app.mount(root)
    expect(root.textContent).toContain('HTTP 503')
    expect(root.querySelector('[role=timer]')?.textContent).toMatch(/1\/5.*2/)
    await vi.advanceTimersByTimeAsync(400)
    expect(root.querySelector('[role=timer]')?.textContent).toMatch(/1\/5.*1/)
    retry.value = { ...retry.value, attempt: 2, retryAtMs: 14400 }
    await nextTick()
    await vi.advanceTimersByTimeAsync(1000)
    expect(root.querySelector('[role=timer]')?.textContent).toMatch(/2\/5.*3/)
    await vi.advanceTimersByTimeAsync(3000)
    expect(root.querySelector('[role=status]')?.textContent).toContain('2/5')
  } finally {
    app.unmount()
    vi.useRealTimers()
  }
})

const modelRetry = {
  id: 'network_retry:current', type: 'network_retry', response_id: 'user-1', status: 'in_progress', label: 'Retrying',
  details: { reason: 'model_unavailable', error: 'server_is_overloaded', attempt: 42, max_retries: null, retry_at_ms: 15000 },
}

test('accepts an unlimited retry only for explicit model recovery on a running turn', () => {
  expect(readNetworkRetry([modelRetry])).toMatchObject({ reason: 'model_unavailable', attempt: 42, maxRetries: null })
  for (const invalid of [{ reason: undefined }, { reason: 'other' }, { max_retries: undefined },
    { max_retries: 60 }, { attempt: 0 }, { attempt: 2.5 }, { retry_at_ms: -1 }]) {
    expect(readNetworkRetry([{ ...modelRetry, details: { ...modelRetry.details, ...invalid } }])).toBeNull()
  }
  expect(readNetworkRetry([{ ...modelRetry, status: 'completed' }])).toBeNull()
})

test.each([false, true])('shows a single model countdown on the owning turn and removes it on recovery, compact=%s', async compact => {
  vi.useFakeTimers()
  vi.setSystemTime(10000)
  setLocale('zh-CN')
  const blocks = ref<LiveActivityBlock[]>([modelRetry])
  const messages: MessageEnvelope[] = [
    { id: 'user-0', role: 'user', parts: [{ type: 'text', text: 'Previous question' }] },
    { id: 'user-1', role: 'user', parts: [{ type: 'text', text: 'Current question' }] },
    { id: 'progress-1', role: 'assistant', parts: [{ type: 'text', text: 'Previous work' }] },
  ]
  const root = document.createElement('div')
  const app = createApp({ render: () => h(MemoryMessageFeed, {
    messages, compact, markdownPreview: false, loadTurnDetails: vi.fn(), liveMessage: 'Partial output',
    activityBlocks: blocks.value, responseState: { response_id: 'user-1', response_input_message_ids: ['user-1'] },
  }) })
  try {
    app.mount(root)
    const turn = root.querySelector('[data-turn-key="turn-user-1"]')!
    expect(root.querySelectorAll('.turn-network-retry')).toHaveLength(1)
    expect(turn.textContent).toContain('等待模型恢复')
    expect(turn.textContent).toContain('已保留进度')
    expect(turn.textContent).toContain('次数不限')
    expect(turn.textContent).toContain('可随时停止')
    expect(turn.textContent).toContain('server_is_overloaded')
    expect(turn.textContent).not.toContain('HTTP 503')
    expect(turn.querySelector('[role=timer]')?.textContent).toMatch(/5 秒后.*第 42 次重试/)
    expect(root.textContent).toContain('Partial output')
    expect(root.textContent).not.toContain('流式传输中')
    await vi.advanceTimersByTimeAsync(5000)
    expect(turn.querySelector('[role=status]')?.textContent).toContain('正在进行第 42 次重试')
    setLocale('en-US')
    await nextTick()
    expect(turn.textContent).toContain('Waiting for the model to recover')
    expect(turn.textContent).toContain('Retry 42 in progress')
    blocks.value = [{ ...modelRetry, details: { ...modelRetry.details, attempt: 43, retry_at_ms: 20000 } }]
    await nextTick()
    expect(root.querySelectorAll('.turn-network-retry')).toHaveLength(1)
    expect(turn.querySelector('[role=timer]')?.textContent).toContain('Retry 43 in 5s')
    blocks.value = []
    await nextTick()
    expect(root.querySelector('.turn-network-retry')).toBeNull()
    expect(root.querySelector('.live-status')).not.toBeNull()
    expect(root.textContent).toContain('Previous work')
  } finally {
    app.unmount()
    setLocale('en-US')
    vi.useRealTimers()
  }
})

test('replaces reconnect notices with model recovery in the node badge without duplicating the activity block', async () => {
  const event = { type: 'runtime_notice' as const, stage: 'model_recovery_retry', message: 'Retry scheduled' }
  expect(formatLiveActivity('runtime_notice', { stage: 'network_reconnecting', message: 'Reconnecting' })).toBe('Reconnecting')
  expect(formatLiveActivity('runtime_notice', event)).toBe('')
  const root = document.createElement('div')
  const app = createApp({ render: () => h(ToolActivityBadge, { event }) })
  try {
    setLocale('zh-CN')
    app.mount(root)
    expect(root.textContent).toContain('等待模型恢复')
    setLocale('en-US')
    await nextTick()
    expect(root.textContent).toContain('Waiting for the model to recover')
  } finally {
    app.unmount()
    setLocale('en-US')
  }
})
